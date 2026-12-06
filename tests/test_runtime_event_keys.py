"""Regression coverage for content-addressed event keys.

A positional key (prefix:epoch:turn) reused by a retried turn collided with the
durable event of the previous attempt, which the store reports as a poisoned
transcript and the member answers with a session rebuild.  One challenge in
bctf-2026 rebuilt 236 sessions on compact-start:1:67 this way.
"""

from __future__ import annotations


from backend.agent.runtime import AgentRuntime
from backend.agent.session import SessionConflict


class MemoryWriter:
    """Append-only transcript with the store's idempotency rule."""

    def __init__(self, session_id: str = "keys_s1") -> None:
        self._session_id = session_id
        self.epoch = 1
        self.items: list[dict] = []

    @property
    def session_id(self) -> str:
        return self._session_id

    def append(self, event_key, kind, payload):
        existing = next((item for item in self.items if item["event_key"] == event_key), None)
        if existing:
            if existing["kind"] != kind or existing["payload"] != payload:
                raise SessionConflict("event key reused with different content")
            return existing
        item = {
            "session_id": self._session_id,
            "sequence": len(self.items) + 1,
            "event_key": event_key,
            "kind": kind,
            "payload": payload,
        }
        self.items.append(item)
        return item

    def events(self, after=0, limit=500):
        return [item for item in self.items if item["sequence"] > after][:limit]

    def save_checkpoint(self, _checkpoint):
        pass

    def record_usage(self, *_args, **_kwargs):
        pass

    def save_calibration(self, _calibration):
        pass

    def record_compaction(self, _summary, *, token_estimate=None):
        pass


def _runtime(**kwargs) -> AgentRuntime:
    return AgentRuntime(
        MemoryWriter(),
        None,
        None,
        system="ipc",
        tools=[],
        compressor=lambda _messages: (
            {"facts": ["workflow confirmed"]},
            [{"role": "user", "content": "recent tail"}],
        ),
        **kwargs,
    )


def _long(content: str) -> list[dict]:
    return [{"role": "user", "content": content * 400}]


def _keys(runtime: AgentRuntime, kind: str) -> list[str]:
    return [item["event_key"] for item in runtime.writer.items if item["kind"] == kind]


def test_same_turn_recompaction_gets_distinct_keys():
    runtime = _runtime(context_token_limit=100, compaction_trigger_ratio=0.1)

    runtime._compact(_long("a"), 67)
    runtime._compact(_long("b"), 67)

    keys = _keys(runtime, "context_compacted")
    assert len(keys) == 2
    assert keys[0] != keys[1]
    assert all(key.startswith("compact:1:67:") for key in keys)


def test_identical_recompaction_keeps_the_start_event_idempotent():
    runtime = _runtime(context_token_limit=100, compaction_trigger_ratio=0.1)
    messages = _long("same")

    runtime._compact(messages, 67)
    runtime._compact(messages, 67)

    starts = [
        item["event_key"]
        for item in runtime.writer.items
        if isinstance(item.get("payload"), dict)
        and item["payload"].get("status") == "compaction.started"
    ]
    assert len(starts) == 1


def test_compaction_attempt_cap_stops_appending():
    runtime = _runtime(
        context_token_limit=100,
        compaction_trigger_ratio=0.1,
        max_compactions_per_turn=2,
    )

    for index in range(5):
        runtime._compact([{"role": "user", "content": "z" * (5000 + index)}], 67)

    assert len(_keys(runtime, "context_compacted")) == 2
    skipped = [
        item for item in runtime.writer.items
        if isinstance(item.get("payload"), dict)
        and item["payload"].get("status") == "compaction.skipped"
    ]
    assert len(skipped) == 1


def test_manual_compaction_keeps_its_counter_key():
    runtime = _runtime()
    history = [{"role": "user", "content": "q0"}]
    history.extend(
        {"role": "assistant", "content": f"step {index} " + "q" * 100}
        for index in range(12)
    )

    runtime._compact(history, 3, force=True)

    manual = [key for key in (item["event_key"] for item in runtime.writer.items) if ":manual:" in key]
    assert manual
    assert manual[0].startswith("compact-start:manual:1:")
    assert "compact:manual:1:1" in manual


def test_provider_key_is_content_addressed_but_keeps_the_turn_readable():
    runtime = _runtime()

    first = runtime._content_key("provider", 7, {"text": "a"})
    repeat = runtime._content_key("provider", 7, {"text": "a"})
    different = runtime._content_key("provider", 7, {"text": "b"})

    assert first == repeat
    assert first != different
    # the resume path reads the completed turn from the segment after the prefix
    assert first.partition(":")[2].partition(":")[0] == "7"

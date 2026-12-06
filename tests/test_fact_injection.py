"""Pure unit tests for dispatch-time fact injection (plan VI).

No database, no container: the renderers are pure and the member methods only
need a stub logger/sandbox, so these run anywhere.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from backend.blackboard import node_store
from backend.core.config import RuntimeConfig
from backend.members import facts as facts_module
from backend.members.base_member import BaseMember, MemberDeps
from backend.members.facts import (
    NO_NEW_FACTS_TEXT,
    PARK_HANDOFF_PREFIX,
    render_snapshot,
)


class Logger:
    def __init__(self):
        self.events = []

    def project(self, event, project_id=None, **fields):
        self.events.append({"event": event, "project_id": project_id, **fields})


class Sandbox:
    def __init__(self, files=None):
        self.files = dict(files or {})

    def read_file(self, path):
        return self.files.get(path)

    def write_file(self, path, content):
        self.files[path] = content


class Adapter:
    config = SimpleNamespace(api_format="mock")


def make_member(**changes):
    logger = changes.pop("logger", None) or Logger()
    sandbox = changes.pop("sandbox", None) or Sandbox()
    values = {
        "db": None,
        "logger": logger,
        "sandbox": sandbox,
        "mcps": SimpleNamespace(names=list),
        "registry": SimpleNamespace(search=lambda *_args, **_kwargs: []),
        "memory": None,
        "runtime": changes.pop("runtime", None),
    }
    values.update(changes)
    return BaseMember("amber", Adapter(), MemberDeps(**values)), logger, sandbox


def fact(fact_id, description="evidence"):
    return {"id": fact_id, "description": description}


# --- snapshot budget / truncation ------------------------------------------


def test_snapshot_respects_budget():
    """15 long facts must render within the 2000-char / 12-item snapshot."""
    entries = [fact(f"f{i:03d}", "long fact " * 60) for i in range(1, 16)]

    snapshot = render_snapshot(entries)

    assert snapshot.chars <= facts_module.DEFAULT_FACTS_INJECT_BUDGET_CHARS
    assert snapshot.handoff == ""
    assert len(snapshot.ids) == facts_module.DEFAULT_FACTS_INJECT_MAX_ITEMS
    assert snapshot.truncated == len(snapshot.ids)


def test_origin_and_goal_never_dropped():
    """Pinned facts survive a budget they alone already exceed."""
    entries = [
        {"id": "origin", "description": "O" * 3000},
        {"id": "goal", "description": "G" * 2500},
    ] + [fact(f"f{i:03d}", "x" * 400) for i in range(1, 16)]

    snapshot = render_snapshot(entries, budget_chars=2000)

    assert set(snapshot.ids) == {"origin", "goal"}
    assert ("O" * 3000) in snapshot.facts  # never truncated
    assert ("G" * 2500) in snapshot.facts
    assert snapshot.dropped == 12  # every ordinary fact gave way to the pinned ones

    tiny = render_snapshot(
        [fact("origin", "ORIGIN"), fact("goal", "GOAL"), fact("f001", "ordinary")],
        budget_chars=1,
    )
    assert set(tiny.ids) == {"origin", "goal"}
    assert "f001" not in tiny.facts


def test_snapshot_is_deterministic():
    """Same fact set -> byte-identical render, whatever the write order."""
    entries = [fact(f"f{i:03d}", f"fact {i} " + "y" * 300) for i in range(1, 10)]

    first = render_snapshot(entries)
    second = render_snapshot(list(entries))
    reversed_order = render_snapshot(list(reversed(entries)))

    assert first.facts == second.facts
    assert first.handoff == second.handoff
    assert reversed_order.facts == first.facts
    assert first.ids == tuple(sorted(first.ids))


# --- re-dispatch de-duplication -------------------------------------------


def test_rerun_injects_only_new_facts():
    entries = [
        fact("origin", "challenge statement"),
        fact("goal", "get the flag"),
        fact("f001", "one"),
        fact("f002", "two"),
    ]

    first = render_snapshot(entries)
    assert set(first.ids) == {"origin", "goal", "f001", "f002"}

    entries.append(fact("f003", "three"))
    second = render_snapshot(entries, injected_ids=first.ids)
    assert second.ids == ("f003",)
    assert "origin" not in second.facts
    assert "f001" not in second.facts

    empty = render_snapshot(entries, injected_ids=[*first.ids, "f003"])
    assert empty.facts == ""
    assert empty.count == 0


def test_no_new_facts_short_circuits():
    member, logger, sandbox = make_member()
    member._progress_path = ".ipc/progress/i001.json"
    member._progress_project_id = "proj_001"
    entries = [fact("origin", "challenge"), fact("goal", "flag"), fact("f001", "one")]

    first = member._snapshot_facts_context(entries)
    assert first["short_circuit"] is False
    assert set(first["snapshot"].ids) == {"origin", "goal", "f001"}

    # A fresh member restoring the same checkpoint sees no new facts.
    revived, _, _ = make_member(sandbox=sandbox)
    revived._restore_progress("proj_001", "i001")
    assert revived.injected_fact_ids == {"origin", "goal", "f001"}

    second = revived._snapshot_facts_context(entries)
    assert second["short_circuit"] is True
    assert second["facts"] == NO_NEW_FACTS_TEXT
    assert second["handoff"] == ""

    # First attempt with an empty graph stays empty instead of claiming dedup.
    fresh, _, _ = make_member()
    empty = fresh._snapshot_facts_context([])
    assert empty["facts"] == ""
    assert empty["short_circuit"] is False


# --- delta rendering -------------------------------------------------------


def test_delta_is_appended_not_replaced():
    member, _logger, sandbox = make_member()
    member._progress_path = ".ipc/progress/i001.json"
    member._progress_project_id = "proj_001"
    member.note_facts([fact("f010", "first"), fact("f011", "second")])

    conversation = [{"role": "user", "content": "prefix that must not change"}]
    messages = member._drain_before_turn(None, "proj_001")

    assert len(messages) == 1
    delta = messages[0]
    assert delta["role"] == "user"
    assert delta["content"].startswith("[facts] ")
    assert "f010" in delta["content"] and "f011" in delta["content"]

    conversation.extend(messages)
    assert conversation[0]["content"] == "prefix that must not change"
    assert conversation[-1] is delta
    assert member.injected_fact_ids == {"f010", "f011"}
    saved = json.loads(sandbox.files[".ipc/progress/i001.json"])
    assert saved["injected_fact_ids"] == ["f010", "f011"]

    # Delivered facts never repeat on a later turn.
    assert member._drain_before_turn(None, "proj_001") == []


def test_delta_respects_turn_budget_and_keeps_rest_pending():
    member, _logger, _sandbox = make_member()
    member.note_facts([fact(f"f{i:03d}", "z" * 500) for i in range(1, 8)])

    messages = member._drain_before_turn(None, "proj_001")

    assert len(messages) == 1
    assert len(messages[0]["content"]) <= facts_module.DEFAULT_FACTS_DELTA_MAX_CHARS
    rendered = set(member.injected_fact_ids)
    pending = {entry["id"] for entry in member.pending_facts}
    assert rendered and pending
    assert rendered.isdisjoint(pending)
    assert rendered | pending == {f"f{i:03d}" for i in range(1, 8)}

    # The deferred facts arrive on the next turn, still bounded.
    follow_up = member._drain_before_turn(None, "proj_001")
    assert follow_up and len(follow_up[0]["content"]) <= facts_module.DEFAULT_FACTS_DELTA_MAX_CHARS


def test_note_facts_is_idempotent_and_bounded():
    member, _logger, sandbox = make_member()
    member._progress_path = ".ipc/progress/i001.json"
    member._progress_project_id = "proj_001"

    member.note_facts([fact("f001", "a"), fact("f001", "updated"), {"id": "", "description": "x"}])
    assert [entry["id"] for entry in member.pending_facts] == ["f001"]
    # Queueing must not write the checkpoint; ids persist only after a render.
    assert ".ipc/progress/i001.json" not in sandbox.files

    member.note_facts([fact("f001", "again")])
    assert len(member.pending_facts) == 1

    member.note_facts([fact(f"f{i:03d}", "z") for i in range(1, 60)])
    assert len(member.pending_facts) == facts_module.PENDING_QUEUE_LIMIT


# --- park handoff segment --------------------------------------------------


def test_handoff_segment_is_separate_and_budgeted():
    digest = {"id": "f900", "description": PARK_HANDOFF_PREFIX + " digest " + "d" * 1850}
    entries = [fact("origin", "challenge statement"), fact("f001", "normal"), digest]

    snapshot = render_snapshot(entries)

    assert snapshot.handoff_chars <= facts_module.DEFAULT_HANDOFF_BUDGET_CHARS
    assert snapshot.handoff_chars > 0
    assert PARK_HANDOFF_PREFIX in snapshot.handoff
    assert PARK_HANDOFF_PREFIX not in snapshot.facts
    assert "f900" in snapshot.handoff_ids
    assert "f900" not in snapshot.ids
    assert snapshot.truncated == 1


# --- checkpoint ------------------------------------------------------------


def test_checkpoint_round_trip_migrates_old_format():
    sandbox = Sandbox({".ipc/progress/i001.json": json.dumps(["step one", "step two"])})
    member, _logger, _sandbox = make_member(sandbox=sandbox)

    member._restore_progress("proj_001", "i001")
    assert member.observations == ["step one", "step two"]
    assert member.injected_fact_ids == set()  # missing key == empty set

    member.injected_fact_ids = {"origin", "f001"}
    member._persist_progress()
    saved = json.loads(sandbox.files[".ipc/progress/i001.json"])
    assert saved == {
        "observations": ["step one", "step two"],
        "injected_fact_ids": ["f001", "origin"],
        "plans_injected_seq": 0,
        "plans_injected_version": [],
    }

    revived, _logger2, _sandbox2 = make_member(sandbox=sandbox)
    revived._restore_progress("proj_001", "i001")
    assert revived.observations == ["step one", "step two"]
    assert revived.injected_fact_ids == {"origin", "f001"}

    sandbox.files[".ipc/progress/i002.json"] = json.dumps({"observations": ["only"]})
    other, _logger3, _sandbox3 = make_member(sandbox=sandbox)
    other._restore_progress("proj_001", "i002")
    assert other.observations == ["only"]
    assert other.injected_fact_ids == set()




# --- own publish path ------------------------------------------------------


class _Row(dict):
    pass


class _Cursor:
    def __init__(self, row):
        self._row = row

    def fetchone(self):
        return self._row

    def fetchall(self):
        return [] if self._row is None else [self._row]


class _FactConnection:
    """Minimal fake of the fact-publish transaction."""

    def execute(self, sql, params=()):
        compact = " ".join(sql.split())
        if "FROM facts WHERE project_id=%s AND description=%s" in compact:
            return _Cursor(None)  # this description is new
        if "RETURNING value" in compact:
            return _Cursor(_Row(value=7))
        return _Cursor(_Row(id="i001"))

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


def test_own_publish_queues_the_fact_before_broadcasting():
    import asyncio

    from backend.members.adapters import MemberAction

    observed = []

    def on_fact(project_id, fact_id, source_member):
        observed.append(
            {
                "project_id": project_id,
                "fact_id": fact_id,
                "source": source_member,
                "queued": [entry["id"] for entry in member.pending_facts],
            }
        )

    member, _logger, _sandbox = make_member(
        db=SimpleNamespace(connect=lambda: _FactConnection()),
        on_fact=on_fact,
    )
    action = MemberAction(kind="fact", args={"description": "claim", "evidence": "proof"})

    result = asyncio.run(
        member._dispatch(
            "proj_001", "i001", "web", action, 1, None, allow_intent=False
        )
    )

    assert result.graph_action == "fact"
    assert "f007" in result.observation
    assert observed == [
        {"project_id": "proj_001", "fact_id": "f007", "source": "amber", "queued": ["f007"]}
    ]

# --- observability ---------------------------------------------------------


def test_facts_observability_events():
    run_events = []

    class Store:
        @staticmethod
        def append_run_event(run_id, kind, payload):
            run_events.append((run_id, kind, payload))

    member, logger, _sandbox = make_member(
        competition_store=Store(),
        competition_assignment={"run_id": "run-1"},
    )
    member._progress_project_id = "proj_001"

    member._log_facts_injected(
        "snapshot", {"count": 3, "chars": 100, "truncated": 1, "dropped": 0}
    )
    injected = next(event for event in logger.events if event["event"] == "facts.injected")
    assert injected["mode"] == "snapshot"
    assert injected["count"] == 3 and injected["chars"] == 100
    assert run_events == [
        (
            "run-1",
            "facts.injected",
            {"mode": "snapshot", "count": 3, "chars": 100, "truncated": 1, "dropped": 0},
        )
    ]

    member._log_facts_skipped("no-new")
    skipped = next(
        event for event in logger.events if event["event"] == "facts.injection_skipped"
    )
    assert skipped["reason"] == "no-new"


def test_observability_failure_never_fails_the_turn():
    class BrokenLogger:
        def project(self, *_args, **_kwargs):
            raise RuntimeError("log sink is down")

    class BrokenStore:
        @staticmethod
        def append_run_event(*_args, **_kwargs):
            raise RuntimeError("event sink is down")

    member, _logger, _sandbox = make_member(
        logger=BrokenLogger(),
        competition_store=BrokenStore(),
        competition_assignment={"run_id": "run-1"},
    )

    member._log_facts_injected("delta", {"count": 1, "chars": 1, "truncated": 0, "dropped": 0})
    member._log_facts_skipped("budget")


# --- config and store ------------------------------------------------------


def test_runtime_config_fact_budget_defaults():
    runtime = RuntimeConfig()

    assert runtime.facts_inject_budget_chars == 2000
    assert runtime.facts_inject_max_items == 12
    assert runtime.facts_inject_item_chars == 120
    assert runtime.facts_delta_max_chars == 300

    with pytest.raises(ValueError):
        RuntimeConfig(facts_inject_item_chars=900, facts_inject_budget_chars=800)


def test_fact_snapshot_selects_pinned_plus_recent_sorted_by_id():
    class FakeCursor:
        def __init__(self, rows):
            self._rows = rows

        def fetchall(self):
            return self._rows

    class FakeConnection:
        def __init__(self):
            self.calls = 0

        def execute(self, sql, params):
            self.calls += 1
            if "'origin', 'goal'" in sql:
                return FakeCursor(
                    [
                        {"id": "origin", "description": "O"},
                        {"id": "goal", "description": "G"},
                    ]
                )
            return FakeCursor(
                [
                    {"id": "f010", "description": "recent"},
                    {"id": "f002", "description": "older"},
                    {"id": "origin", "description": "O"},
                ]
            )

    rows = node_store.fact_snapshot(FakeConnection(), "proj_001", 12)

    assert [row.id for row in rows] == ["f002", "f010", "goal", "origin"]
    assert all(row.created_at is None for row in rows)

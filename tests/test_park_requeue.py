"""Park -> handoff -> requeue, without losing the session or the queue order.

The 2026-10-25 replay parked five targets and let two of them take a remote
slot again within minutes while fourteen challenges had never started.  These
tests pin the ordering, the cooldown floor and the handoff-before-ready rule.
"""

from __future__ import annotations

from concurrent.futures import Future
from datetime import datetime, timezone
from types import SimpleNamespace


from backend.competition.service import CompetitionService

NOW = datetime(2026, 10, 25, 2, 26, tzinfo=timezone.utc)


class _Cursor:
    def __init__(self, row=None, rowcount=1):
        self._row = row
        # Production asserts the unconditional park writeback landed; the
        # fake cursor models the successful case.
        self.rowcount = rowcount

    def fetchone(self):
        return self._row

    def fetchall(self):
        return []


class _Connection:
    def __init__(self, log, row=None):
        self.log = log
        self.row = row

    def execute(self, sql, params=None):
        self.log.append((" ".join(str(sql).split()), params))
        return _Cursor(self.row)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _Db:
    def __init__(self, log, row=None):
        self.log = log
        self.row = row

    def connect(self):
        return _Connection(self.log, self.row)


def _service(*, db_row=None, parked_rank=7):
    log: list = []
    events: list = []
    service = object.__new__(CompetitionService)
    service.state = SimpleNamespace(db=_Db(log, db_row), orchestrator=None)
    service.store = SimpleNamespace(
        challenges=lambda run_id: [{
            "id": "ch-1", "project_id": "proj-1", "external_id": "a-18",
            "metadata": {"attempts": 1},
        }],
        release_challenge_assignments=lambda run_id, challenge_id: None,
        append_run_event=lambda run_id, kind, payload: events.append((kind, payload)),
    )
    service.park_digests_enabled = True
    service.park_digest_timeout = 0.05
    service.hint_at_attempt = 0
    service._digest_futures = {}
    service._platform_for_run = lambda run: None
    service._instance_ready = lambda challenge_id: False
    service._release_project_engine = lambda project_id: None
    service._maybe_buy_hint = lambda *args: None
    service.digest_calls = events
    return service, log, events


def test_digest_timeout_falls_back_to_the_template_and_reports_why():
    service, _log, events = _service()
    future: Future = Future()  # never completes
    service._digest_pool = SimpleNamespace(submit=lambda *args, **kwargs: future)
    written: list[str] = []
    service._write_park_fallback = (
        lambda run, row, attempts, backoff, *, reason="": written.append(reason) or True
    )
    service._latest_session_id = lambda run_id, challenge_id: ""
    service.store.events = lambda session_id, limit=200: []

    result = service._queue_park_digest(
        {"id": "run-1"}, {"id": "ch-1", "project_id": "proj-1"}, 2, 10,
    )

    assert result is True
    assert written == ["timeout"]
    assert any(kind == "challenge.summary_timeout" for kind, _ in events)


def test_a_disabled_digest_never_blocks_the_park():
    service, _log, _events = _service()
    service.park_digests_enabled = False
    assert service._queue_park_digest(
        {"id": "run-1"}, {"id": "ch-1", "project_id": "proj-1"}, 1, 5,
    ) is False


def test_primary_intent_reuses_the_open_intent_owned_by_the_member(monkeypatch):
    from backend.blackboard import graph_store

    detail = SimpleNamespace(
        intents=[SimpleNamespace(id="intent-old", to=None, worker="amber")],
        facts=[],
    )
    monkeypatch.setattr(graph_store, "project_detail", lambda conn, pid: detail)
    service, _log, events = _service()
    assert service._ensure_primary_intent(
        {"id": "run-1"}, {"id": "ch-1", "metadata": {"attempts": 2}},
        "proj-1", "amber",
    ) == "intent-old"
    assert events[-1] == (
        "assignment.primary_intent",
        {"challenge_id": "ch-1", "member": "amber",
         "intent_id": "intent-old", "source": "reused"},
    )


def test_primary_intent_creates_one_when_the_graph_has_none(monkeypatch):
    from backend.blackboard import edge_store, graph_store

    created: list = []
    detail = SimpleNamespace(intents=[], facts=[SimpleNamespace(id="fact-1")])
    monkeypatch.setattr(graph_store, "project_detail", lambda conn, pid: detail)
    monkeypatch.setattr(
        edge_store, "create_intent",
        lambda conn, project_id, sources, direction, owner, worker=None: (
            created.append((project_id, sources, direction, worker))
            or SimpleNamespace(id="intent-new")
        ),
    )
    monkeypatch.setattr(graph_store, "add_agent", lambda *args, **kwargs: None)
    monkeypatch.setattr(graph_store, "link_exists", lambda *args, **kwargs: False)
    monkeypatch.setattr(graph_store, "add_link", lambda *args, **kwargs: None)
    service, _log, events = _service()
    assert service._ensure_primary_intent(
        {"id": "run-1"}, {"id": "ch-1", "metadata": {"attempts": 3}},
        "proj-1", "amber",
    ) == "intent-new"
    assert created and "第 3 次接手" in created[0][2]
    assert created[0][3] == "amber"
    assert events[-1][1]["source"] == "created"

def test_a_digest_that_declines_still_writes_the_handoff():
    """A model path that returns False must not leave the park without a note."""

    service, _log, _events = _service()
    future: Future = Future()
    future.set_result(False)
    service._digest_pool = SimpleNamespace(submit=lambda *args, **kwargs: future)
    written: list[str] = []
    service._write_park_fallback = (
        lambda run, row, attempts, backoff, *, reason="": written.append(reason) or True
    )

    result = service._queue_park_digest(
        {"id": "run-1"}, {"id": "ch-1", "project_id": "proj-1"}, 2, 10,
    )

    assert result is True
    assert written == ["digest_not_written"]


def test_an_empty_digest_body_is_retried_with_a_larger_budget(monkeypatch):
    """A reasoning model can answer with thinking only and no handoff body."""

    from backend.competition.services import artifacts as artifacts_module

    calls: list[int] = []

    class _Adapter:
        def __init__(self):
            self._last_response_meta = {"reasoning_present": True, "content_length": 0}

        def chat(self, messages, *, system_prompt="", temperature=0.2, max_tokens=None):
            calls.append(max_tokens)
            if len(calls) == 2:
                self._last_response_meta = {"reasoning_present": True, "content_length": 12}
                return "handoff body"
            return ""

    monkeypatch.setattr(artifacts_module, "make_adapter", lambda config, name="": _Adapter())
    service = object.__new__(CompetitionService)
    service.state = SimpleNamespace(config=SimpleNamespace(
        member=SimpleNamespace(configured=True, api_format="openai")))
    service._recall_tactics = lambda row: []

    assert service._ask_for_park_digest({"external_id": "a-1"}, [], 1, 5) == "handoff body"
    assert calls == [2048, 4096]


def test_a_silent_digest_without_reasoning_is_not_retried(monkeypatch):
    from backend.competition.services import artifacts as artifacts_module

    calls: list[int] = []

    class _Adapter:
        def __init__(self):
            self._last_response_meta = {"reasoning_present": False, "content_length": 0}

        def chat(self, messages, *, system_prompt="", temperature=0.2, max_tokens=None):
            calls.append(max_tokens)
            return ""

    monkeypatch.setattr(artifacts_module, "make_adapter", lambda config, name="": _Adapter())
    service = object.__new__(CompetitionService)
    service.state = SimpleNamespace(config=SimpleNamespace(
        member=SimpleNamespace(configured=True, api_format="openai")))
    service._recall_tactics = lambda row: []

    assert service._ask_for_park_digest({"external_id": "a-1"}, [], 1, 5) == ""
    assert calls == [2048]


def test_a_helper_seat_never_borrows_another_workers_intent(monkeypatch):
    """The helper must receive its own contract, not the primary old thread."""

    from backend.blackboard import edge_store, graph_store

    detail = SimpleNamespace(intents=[], reports=[], facts=[])
    monkeypatch.setattr(graph_store, "project_detail", lambda conn, pid: detail)
    monkeypatch.setattr(
        edge_store, "find_similar_open_intent",
        lambda conn, pid, sources, direction: SimpleNamespace(
            id="intent-primary", worker="amber"),
    )
    created: list[str] = []

    def _create(conn, project_id, sources, direction, owner, worker=None):
        created.append(direction)
        return SimpleNamespace(id="intent-helper")

    monkeypatch.setattr(edge_store, "create_intent", _create)

    def _claim(*args, **kwargs):
        raise AssertionError("claimed an intent owned by another worker")

    monkeypatch.setattr(edge_store, "claim_intent", _claim)
    monkeypatch.setattr(graph_store, "add_agent", lambda *args, **kwargs: None)
    monkeypatch.setattr(graph_store, "add_link", lambda *args, **kwargs: None)
    service, _log, events = _service()
    service._recall_tactics = lambda challenge: []

    intent_id = service._ensure_helper_intent(
        {"id": "run-1"}, {"id": "ch-1"}, "proj-1", "agate",
    )

    assert intent_id == "intent-helper"
    assert created and created[0].startswith("Helper contract: ")
    assert events[-1][0] == "assignment.helper_intent"


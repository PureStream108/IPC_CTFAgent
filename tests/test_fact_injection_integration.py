"""Plan VI integration: dispatch-time fact injection against a real database.

The unit tests pin the pure renderers. These tests pin the member-side wiring:
one snapshot per attempt, a re-dispatch that carries only new ids, a no-new
short circuit, a bounded [facts] delta on the next turn, and the separately
budgeted park-handoff segment.
"""

from __future__ import annotations

import pytest

from backend.blackboard import edge_store, graph_store, node_store
from backend.blackboard.db import Database
from backend.core.config import MemberConfig, RuntimeConfig
from backend.core.logging_util import IPCLogger
from backend.mcp.mcp_client import MCPRegistry
from backend.members import facts as fact_injection
from backend.members.base_member import MemberDeps
from backend.members.factory import create_member
from backend.memory.memory_mcp import build_memory_mcp
from backend.memory.memory_store import MemoryStore
from backend.sandbox.sandbox import LocalSandbox
from backend.tools.tool_registry import ToolRegistry

pytestmark = pytest.mark.postgres


@pytest.fixture
def env(tmp_path):
    db = Database().configure()
    memory = MemoryStore(db).configure()
    registry = ToolRegistry().load()
    mcps = MCPRegistry()
    mcps.register(build_memory_mcp(memory))
    sandbox = LocalSandbox("facts-injection", tmp_path / "ws")
    sandbox.start()
    runtime = RuntimeConfig()
    deps = MemberDeps(
        db=db,
        logger=IPCLogger(tmp_path / "logs", enabled=True),
        sandbox=sandbox,
        mcps=mcps,
        registry=registry,
        memory=memory,
        eval_interval=7,
        max_steps=20,
        runtime=runtime,
    )
    try:
        yield db, deps, runtime
    finally:
        sandbox.stop()
        db.close()


def _member(deps, name="jade"):
    return create_member(MemberConfig(name=name, api_format="mock"), deps)


def _project(db, *, origin="origin", goal="get the flag"):
    with db.connect() as connection:
        pid = graph_store.create_project(connection, "Facts", origin, goal, "web")
        intent = edge_store.create_intent(
            connection, pid, ["origin"], "explore", "diamond"
        )
    return pid, intent.id


def _events(deps, pid, event):
    return [
        entry for entry in deps.logger.read_log("project", pid, None)
        if entry.get("event") == event
    ]


def test_dispatch_injects_one_budgeted_snapshot_per_attempt(env):
    db, deps, runtime = env
    pid, intent_id = _project(db)
    with db.connect() as connection:
        for index in range(15):
            node_store.create_fact(
                connection, pid, f"fact {index}: " + ("x" * 320),
            )
    # Force the budget below the item total so the overflow path is exercised.
    runtime.facts_inject_budget_chars = 400
    member = _member(deps)
    member._restore_progress(pid, intent_id)

    context = member._build_context(pid, intent_id, "web", 0, True, True)

    assert isinstance(context["facts"], str)
    assert len(context["facts"]) <= runtime.facts_inject_budget_chars
    assert "origin: origin" in context["facts"]
    assert "goal: get the flag" in context["facts"]
    injected = _events(deps, pid, "facts.injected")
    assert len(injected) == 1
    assert injected[0]["mode"] == "snapshot"
    assert injected[0]["chars"] <= runtime.facts_inject_budget_chars
    assert injected[0]["dropped"] > 0
    assert injected[0]["count"] <= runtime.facts_inject_max_items + 2

    # Same attempt, later build: the snapshot may be re-rendered but the
    # dispatch event is emitted exactly once.
    member._build_context(pid, intent_id, "web", 1, True, False)
    assert len(_events(deps, pid, "facts.injected")) == 1


def test_rerun_injects_only_new_facts(env):
    db, deps, runtime = env
    pid, intent_id = _project(db)
    with db.connect() as connection:
        node_store.create_fact(connection, pid, "shared clue: /backup exposed")
    first = _member(deps)
    first._restore_progress(pid, intent_id)
    first_context = first._build_context(pid, intent_id, "web", 0, True, True)
    assert "shared clue" in first_context["facts"]

    with db.connect() as connection:
        fresh = node_store.create_fact(connection, pid, "brand new clue: admin cookie")
    second = _member(deps)
    second._restore_progress(pid, intent_id)
    second_context = second._build_context(pid, intent_id, "web", 0, False, True)

    assert fresh.id in second_context["facts"]
    assert "brand new clue" in second_context["facts"]
    assert "shared clue" not in second_context["facts"]
    assert "origin:" not in second_context["facts"]
    latest = _events(deps, pid, "facts.injected")[-1]
    assert latest["mode"] == "snapshot" and latest["count"] == 1


def test_no_new_facts_short_circuits(env):
    db, deps, _runtime = env
    pid, intent_id = _project(db)
    first = _member(deps)
    first._restore_progress(pid, intent_id)
    first._build_context(pid, intent_id, "web", 0, True, True)

    second = _member(deps)
    second._restore_progress(pid, intent_id)
    context = second._build_context(pid, intent_id, "web", 0, False, True)

    assert context["facts"] == fact_injection.NO_NEW_FACTS_TEXT
    assert context["facts_snapshot"] == fact_injection.NO_NEW_FACTS_TEXT
    assert context["handoff"] == ""
    skipped = _events(deps, pid, "facts.injection_skipped")
    assert skipped and skipped[-1]["reason"] == "no-new"


def test_mid_session_fact_is_visible_next_turn_once(env):
    db, deps, runtime = env
    pid, intent_id = _project(db)
    member = _member(deps)
    member._restore_progress(pid, intent_id)
    member.note_facts([
        {"id": "f901", "description": "teammate confirmed /flag is readable"},
    ])
    member.note_facts([
        {"id": "f901", "description": "duplicate delivery must be ignored"},
    ])

    messages = member._drain_before_turn(None, pid)
    fact_messages = [
        message for message in messages
        if str(message.get("content", "")).startswith(fact_injection.FACTS_DELTA_PREFIX)
    ]
    assert len(fact_messages) == 1
    content = fact_messages[0]["content"]
    assert "f901" in content and "teammate confirmed" in content
    assert "duplicate delivery" not in content
    assert len(content) <= runtime.facts_delta_max_chars
    delta_events = _events(deps, pid, "facts.injected")
    assert delta_events and delta_events[-1]["mode"] == "delta"
    assert "f901" in deps.sandbox.read_file(member._progress_path)

    again = member._drain_before_turn(None, pid)
    assert not [
        message for message in again
        if str(message.get("content", "")).startswith(fact_injection.FACTS_DELTA_PREFIX)
    ]


def test_park_handoff_is_separate_and_bounded(env):
    db, deps, runtime = env
    pid, intent_id = _project(db)
    digest = "【park 交接】" + ("y" * 1850)
    with db.connect() as connection:
        node_store.create_fact(connection, pid, digest)
        for index in range(3):
            node_store.create_fact(connection, pid, f"ordinary fact {index}")
    member = _member(deps)
    member._restore_progress(pid, intent_id)

    context = member._build_context(pid, intent_id, "web", 0, True, True)

    assert len(context["facts"]) <= runtime.facts_inject_budget_chars
    assert len(context["handoff"]) <= fact_injection.DEFAULT_HANDOFF_BUDGET_CHARS
    assert "park 交接" in context["handoff"]
    assert "park 交接" not in context["facts"]
    assert "ordinary fact" in context["facts"]

def test_member_context_carries_rejected_flags_and_tally(env):
    db, deps, runtime = env
    pid, intent_id = _project(db)
    rejected = ["flag{first}", "flag{second}"]
    with db.connect() as connection:
        for index, value in enumerate(rejected):
            connection.execute(
                """INSERT INTO flag_submissions (project_id, candidate, normalized_flag,
                       status, source, idempotency_key, created_at)
                   VALUES (%s, %s, %s, 'rejected', 'test', %s, now())""",
                (pid, value, value, f"key:{pid}:{index}"),
            )
    member = _member(deps)
    member._restore_progress(pid, intent_id)

    context = member._build_context(pid, intent_id, "web", 0, True, True)
    notes = "\n".join(context["runtime_notes"])

    assert "verified=0, rejected=2" in notes
    assert "flag{first}" in notes and "flag{second}" in notes
    assert "do NOT resubmit" in notes
    assert "was already obtained as unverified" in notes

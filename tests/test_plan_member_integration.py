import asyncio
from types import SimpleNamespace

import pytest

from backend.core.config import MemberConfig
from backend.core.logging_util import IPCLogger
from backend.mcp.mcp_client import MCPRegistry
from backend.members.adapters import MemberAction
from backend.members.base_member import MemberDeps
from backend.members.factory import create_member
from backend.memory.memory_mcp import build_memory_mcp
from backend.memory.memory_store import MemoryStore
from backend.sandbox.sandbox import LocalSandbox
from backend.tools.tool_registry import ToolRegistry
from tests.test_graph_idle_service import planning as planning_fixture

planning = planning_fixture
pytestmark = pytest.mark.postgres


def member_for(service, seat, tmp_path, script):
    memory = MemoryStore(service.state.db).configure()
    mcps = MCPRegistry()
    mcps.register(build_memory_mcp(memory))
    sandbox = LocalSandbox("plan-member", tmp_path / "workspace")
    sandbox.start()
    deps = MemberDeps(
        db=service.state.db,
        logger=IPCLogger(tmp_path / "member-logs", enabled=True),
        sandbox=sandbox,
        mcps=mcps,
        registry=ToolRegistry().load(),
        memory=memory,
        competition_assignment=seat,
        competition_store=service.store,
        runtime=service.state.config.runtime,
        max_actions_per_task=2,
    )
    return create_member(
        MemberConfig(name=seat["member"], api_format="mock"), deps, script=script
    )


def test_real_member_report_to_ledger_to_next_context(planning, tmp_path):
    service, run, challenge, seat, iid = planning
    member = member_for(
        service,
        seat,
        tmp_path,
        [
            {
                "action": "report",
                "progress": "verified a candidate surface",
                "difficulty": "medium",
                "directions": ["compare response channels"],
            },
            {"action": "done", "reason": "handoff"},
        ],
    )
    try:
        member.solve(challenge["project_id"], iid, "web", is_initial=True)
        service._process_plan_events(run)
        plans = service.store.recent_plans(challenge["id"])
        assert plans[0]["source"] == "member"
        assert plans[0]["directions"] == ["compare response channels"]
        assert plans[0]["outcome"] == "pending"  # created during this task
        kinds = [e["kind"] for e in service.store.run_events(run["id"])]
        assert "plan.reported" in kinds and "member_task_finished" in kinds
        # A new assignment reads the same durable ledger even after recreating the Member.
        next_member = member_for(service, seat, tmp_path / "next", [{"action": "done"}])
        next_member._restore_progress(challenge["project_id"], iid)
        text = next_member._plan_ledger_context()
        assert "compare response channels" in text and "不是步骤清单" in text
        assert next_member._plan_ledger_context() == ""
        next_member.stop()
    finally:
        member.stop()
        member.deps.sandbox.stop()


def test_hard_binding_blocks_before_sandbox(planning, tmp_path):
    service, run, challenge, seat, iid = planning
    command = "echo forbidden > binding-marker.txt"
    plan = service.store.append_plan(
        run["id"],
        challenge["id"],
        source="human",
        member=seat["member"],
        ban_repeats=[command],
    )
    service._settle_plan(
        run,
        challenge,
        plan,
        {},
        {
            "steps": 1,
            "signature": plan["evidence"]["progress_sig"],
            "repeated_paths": [command],
        },
    )
    member = member_for(service, seat, tmp_path, [{"action": "done"}])
    try:
        result = asyncio.run(
            member._dispatch(
                challenge["project_id"],
                iid,
                "web",
                MemberAction(kind="bash", args={"command": command}),
                1,
                None,
                allow_intent=True,
            )
        )
        assert result.invalid_action and "禁止重复" in result.observation
        assert not (tmp_path / "workspace" / "binding-marker.txt").exists()
    finally:
        member.stop()
        member.deps.sandbox.stop()


@pytest.mark.parametrize(
    "action",
    [
        MemberAction(kind="memory", args={"query": "sql"}),
        MemberAction(kind="memory_get", args={"id": "m1"}),
        MemberAction(
            kind="tool",
            args={"server": "memory", "tool": "memory_get", "args": {"id": "m1"}},
        ),
    ],
)
def test_competition_memory_cannot_be_read_via_legacy_or_mcp(
    planning, tmp_path, action
):
    service, _run, challenge, seat, iid = planning
    member = member_for(service, seat, tmp_path, [{"action": "done"}])
    try:
        result = asyncio.run(
            member._dispatch(
                challenge["project_id"], iid, "web", action, 1, None, allow_intent=True
            )
        )
        assert result.invalid_action
        assert "memory" not in member._available_mcp_names()
    finally:
        member.stop()
        member.deps.sandbox.stop()


def test_park_digest_gets_tactic_reference(planning, monkeypatch):
    service, _run, challenge, _seat, _iid = planning
    import backend.competition.services.artifacts as artifacts

    prompts = []
    service.state.config.member = SimpleNamespace(configured=True, api_format="openai")
    monkeypatch.setattr(
        service, "_recall_tactics", lambda _: [{"tactic": "independent observation"}]
    )
    monkeypatch.setattr(
        artifacts,
        "make_adapter",
        lambda *a, **k: SimpleNamespace(
            chat=lambda messages, **kw: (
                prompts.append(messages[0]["content"]) or "handoff"
            )
        ),
    )
    assert service._ask_for_park_digest(challenge, [], 1, 5) == "handoff"
    assert "independent observation" in prompts[0]

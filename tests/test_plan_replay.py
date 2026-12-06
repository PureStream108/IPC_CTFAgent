"""18 scripted challenge traces through the real coordinator and PostgreSQL.

This verifies deterministic transitions and observability. It does not measure
live model success, human false exhaustion judgments or real benchmark deltas.
"""

from types import SimpleNamespace

import pytest

from backend.blackboard import edge_store, graph_store, node_store
from backend.core.config import RuntimeConfig
from tests.test_graph_idle_service import finish, planning as planning_fixture

planning = planning_fixture
pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("threshold,expected_exhausted", [(0, 0), (6, 9)])
def test_eighteen_challenge_replay(planning, threshold, expected_exhausted):
    service, run, initial, _seat, _iid = planning
    service.state.config.runtime = RuntimeConfig(
        graph_idle_empty_plans=threshold, memory_inject_mode="off"
    )
    service.store.release_challenge_assignments(run["id"], initial["id"])
    service.store.set_challenge_state(initial["id"], "cancelled")
    for index in range(18):
        row = service.store.register_challenge(
            run["id"],
            f"replay-{index}",
            {"title": f"trace {index}", "category": "web", "attempts": 2},
        )
        with service.state.db.connect() as conn:
            pid = graph_store.create_project(
                conn, f"trace {index}", "scripted trace", "verify evidence", "web"
            )
            intent = edge_store.create_intent(
                conn, pid, ["origin"], "validate distinct evidence", "diamond"
            )
        service.store.link_project(row["id"], pid)
        service.store.mark_ready(row["id"])
        seat = service.store.assign(run["id"], row["id"], "amber", service.owner)
        challenge = next(
            c for c in service.store.challenges(run["id"]) if c["id"] == row["id"]
        )
        band = index % 6
        plan = service.store.append_plan(
            run["id"],
            row["id"],
            source="human",
            member="amber",
            directions=["verify an independent signal"],
            must_intents=[intent.id] if band == 4 else [],
        )
        service.store.begin_plan_task(seat, f"initial-{index}", intent.id)
        if band < 2:
            with service.state.db.connect() as conn:
                node_store.create_fact(conn, pid, "an independently observed signal")
            finish(service, run, seat, intent.id, f"{index}-progress")
        elif band == 4:
            finish(service, run, seat, intent.id, f"{index}-ignored", claimed=False)
            service.store.record_member_report(
                seat,
                SimpleNamespace(
                    id=f"report-{index}",
                    progress="same binding",
                    directions=["replacement forbidden"],
                ),
                task_id=f"report-task-{index}",
            )
            assert service.store.recent_plans(row["id"])[0]["id"] == plan["id"]
            with service.state.db.connect() as conn:
                node_store.create_fact(conn, pid, "the tightened binding was executed")
            finish(service, run, seat, intent.id, f"{index}-recovered")
        else:
            for turn in range(6):
                finish(
                    service,
                    run,
                    seat,
                    intent.id,
                    f"{index}-{turn}",
                    steps=0 if band == 5 else 1,
                )
        service.store.release_challenge_assignments(run["id"], challenge["id"])
    metrics = service.store.plan_metrics(run["id"])
    assert metrics["exhausted_challenges"] == expected_exhausted
    assert metrics["binding_tightened"] == 3
    assert metrics["binding_retired"] == 0
    assert metrics["outcomes"]["oracle"] == 9
    service._write_run_summary(run)
    summary = [
        e
        for e in service.store.run_events(run["id"], limit=1000)
        if e["kind"] == "run.summary"
    ][-1]
    assert summary["payload"]["exhausted_challenges"] == expected_exhausted
    assert summary["payload"]["binding_tightened"] == 3

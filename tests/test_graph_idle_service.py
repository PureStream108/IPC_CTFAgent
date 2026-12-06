from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from psycopg.types.json import Jsonb

from backend.blackboard import edge_store, node_store
from backend.competition.fixture import FixturePlatform
from backend.competition.store import CompetitionConflict
from backend.core.config import RuntimeConfig
from backend.platform.mapping import PlatformChallenge
from tests.test_competition_service_fixture import _new_fixture_service

pytestmark = pytest.mark.postgres


@pytest.fixture
def planning(tmp_path):
    platform = FixturePlatform(
        [
            PlatformChallenge(
                external_id="plans",
                title="Plans",
                category="web",
                description="fixture",
            )
        ]
    )
    db, service, state, _ops, workflow = _new_fixture_service(
        tmp_path, platform, "plans"
    )
    state.config.runtime = RuntimeConfig(memory_inject_mode="off")
    run = service.start(workflow, "test-plan-ledger")["run"]
    service.tick()
    challenge = service.store.challenges(run["id"])[0]
    seat = next(
        s
        for s in service.store.assignments(run["id"], active_only=True)
        if s["role"] == "primary"
    )
    with db.connect() as conn:
        intent = edge_store.create_intent(
            conn, challenge["project_id"], ["origin"], "explore", "diamond"
        )
        conn.execute(
            "UPDATE competition_challenges SET metadata=metadata || %s WHERE id=%s",
            (Jsonb({"attempts": 2}), challenge["id"]),
        )
    try:
        yield service, run, challenge, seat, intent.id
    finally:
        service.shutdown()
        db.close()


def finish(service, run, seat, iid, n, *, steps=1, claimed=True, repeats=()):
    task = service.store.begin_plan_task(seat, f"task-{n}", iid)
    if claimed:
        task["claimed_intents"] = [iid]
    service.store.finish_plan_task(seat, task, steps=steps, repeated_paths=repeats)
    service._process_plan_events(run)
    return task


def test_six_idle_tasks_exhaust_cleanup_and_reset(planning):
    service, run, challenge, seat, iid = planning
    for n in range(6):
        finish(service, run, seat, iid, n)
    row = service.store.challenges(run["id"])[0]
    assert row["state"] == "exhausted"
    assert row["metadata"]["idle_plans"] == 6
    assert row["metadata"]["exhausted_reason"] == "graph_idle"
    assert "retry_at" not in row["metadata"]
    assert not service.store.assignments(run["id"], active_only=True)
    assert service.store.plan_metrics(run["id"])["exhausted_challenges"] == 1
    exhausted = [
        e
        for e in service.store.run_events(run["id"])
        if e["kind"] == "challenge.exhausted"
    ]
    assert len(exhausted) == 1 and exhausted[0]["payload"]["attempts"] == 2
    assert (
        exhausted[0]["payload"]["elapsed_minutes"] < 120
    )  # >= 60% ahead of five hours
    service._process_plan_events(run)
    assert (
        len(
            [
                e
                for e in service.store.run_events(run["id"])
                if e["kind"] == "challenge.exhausted"
            ]
        )
        == 1
    )
    current = service.store.get_run(run["id"])
    snapshot = service.control(run["id"], "reset_exhausted", current["revision"])
    assert snapshot["challenges"][0]["state"] == "ready"
    assert not snapshot["challenges"][0]["assignments"]
    assert snapshot["challenges"][0]["metadata"]["idle_plans"] == 0
    service.tick()
    assert service.store.assignments(run["id"], active_only=True)


def test_exhaustion_ignores_the_attempt_quota(planning):
    """The graph-idle verdict is evidence-only.

    The time-slice park that used to raise the attempt counter is gone, so the
    verdict may no longer wait for an attempt quota: six idle plans exhaust a
    challenge that never grew the graph, whatever its attempt count says.
    """

    service, run, challenge, seat, iid = planning
    with service.state.db.connect() as conn:
        conn.execute(
            "UPDATE competition_challenges SET metadata=metadata || '{\"attempts\":1}'::jsonb WHERE id=%s",
            (challenge["id"],),
        )
    for n in range(5):
        finish(service, run, seat, iid, n)
    assert service.store.challenges(run["id"])[0]["state"] == "solving"
    finish(service, run, seat, iid, 5)
    row = service.store.challenges(run["id"])[0]
    assert row["state"] == "exhausted"
    assert row["metadata"]["idle_plans"] == 6


def test_disabling_the_idle_guard_keeps_the_challenge_alive(planning):
    service, run, challenge, seat, iid = planning
    service.state.config.runtime.graph_idle_empty_plans = 0
    for n in range(7):
        finish(service, run, seat, iid, n)
    assert service.store.challenges(run["id"])[0]["state"] == "solving"


def test_long_job_exemption_and_fact_growth(planning):
    service, run, challenge, seat, iid = planning
    from backend.agent.jobs import AgentJobStore

    job = AgentJobStore(service.state.db).start(
        seat["session_id"], "compile", project_id=challenge["project_id"]
    )
    with service.state.db.connect() as conn:
        conn.execute(
            "UPDATE agent_jobs SET started_at=now()-interval '301 seconds' WHERE id=%s",
            (job["id"],),
        )
    finish(service, run, seat, iid, 1)
    assert service.store.challenges(run["id"])[0]["metadata"]["idle_plans"] == 0
    with service.state.db.connect() as conn:
        conn.execute("UPDATE agent_jobs SET state='exited' WHERE id=%s", (job["id"],))
    finish(service, run, seat, iid, 2)
    assert service.store.challenges(run["id"])[0]["metadata"]["idle_plans"] == 1
    with service.state.db.connect() as conn:
        node_store.create_fact(conn, challenge["project_id"], "a new observation")
    finish(service, run, seat, iid, 3)
    assert service.store.challenges(run["id"])[0]["metadata"]["idle_plans"] == 0


def test_ledger_concurrent_seq_and_report_idempotency(planning):
    service, run, challenge, seat, iid = planning
    with ThreadPoolExecutor(max_workers=4) as pool:
        plans = list(
            pool.map(
                lambda n: service.store.append_plan(
                    run["id"],
                    challenge["id"],
                    source="member",
                    member=seat["member"],
                    directions=[str(n)],
                ),
                range(12),
            )
        )
    assert sorted(p["seq"] for p in plans) == list(range(1, 13))
    report = SimpleNamespace(id="r1", progress="diagnosis", directions=["a", "b"])
    service.store.record_member_report(seat, report, task_id="report-task")
    service.store.record_member_report(seat, report, task_id="report-task")
    assert service.store.recent_plans(challenge["id"])[0]["seq"] == 13


def test_report_then_finish_counts_once_and_next_task_sees_plan(planning):
    service, run, challenge, seat, iid = planning
    task = service.store.begin_plan_task(seat, "report-task", iid)
    service.store.record_member_report(
        seat,
        SimpleNamespace(id="report1", progress="stuck", directions=["new direction"]),
        task_id=task["task_id"],
    )
    service._process_plan_events(run)
    service.store.finish_plan_task(seat, task, steps=2)
    service._process_plan_events(run)
    assert service.store.challenges(run["id"])[0]["metadata"]["idle_plans"] == 1
    assert service.store.recent_plans(challenge["id"])[0]["outcome"] == "pending"
    finish(service, run, seat, iid, "next")
    assert service.store.recent_plans(challenge["id"])[0]["outcome"] == "executed"


def test_stale_member_cannot_write_or_reset(planning):
    service, run, challenge, seat, iid = planning
    bad = {**seat, "epoch": seat["epoch"] + 1}
    with pytest.raises(CompetitionConflict):
        service.store.begin_plan_task(bad, "bad", iid)
    with pytest.raises(CompetitionConflict):
        service.store.reset_challenge_exhausted(run["id"], revision=run["revision"] - 1)


def test_one_recall_chance_before_exhaustion(planning, monkeypatch):
    service, run, challenge, seat, iid = planning
    service.state.config.runtime.graph_idle_empty_plans = 1
    monkeypatch.setattr(
        service, "_recall_tactics", lambda _: [{"tactic": "independent evidence"}]
    )
    finish(service, run, seat, iid, 1)
    plan = service.store.recent_plans(challenge["id"])[0]
    assert plan["source"] == "policy" and plan["must_intents"] == []
    assert service.store.challenges(run["id"])[0]["state"] == "solving"
    finish(service, run, seat, iid, 2)
    assert service.store.challenges(run["id"])[0]["state"] == "exhausted"


def test_queued_reset_waits_until_next_tick_to_schedule(planning):
    service, run, challenge, seat, iid = planning
    service.store.set_challenge_exhausted(run["id"], challenge["id"])
    service._cleanup_exhausted(run)
    current = service.store.get_run(run["id"])
    service.control(
        run["id"],
        "reset_exhausted",
        current["revision"],
        operation_id="reset-exhausted-1",
    )
    service.tick()
    assert service.store.challenges(run["id"])[0]["state"] == "ready"
    assert not service.store.assignments(run["id"], active_only=True)
    service.tick()
    assert service.store.assignments(run["id"], active_only=True)


def test_human_steering_validates_intent_ids_and_revision(planning):
    service, run, challenge, seat, iid = planning
    revision = service.store.get_run(run["id"])["revision"]
    with pytest.raises(ValueError, match="intent ids"):
        service.control(
            run["id"],
            "steer",
            revision,
            challenge_id=challenge["id"],
            must_intents=["unknown"],
        )
    plan = service.control(
        run["id"],
        "steer",
        revision,
        challenge_id=challenge["id"],
        must_intents=[iid],
        directions=["verify"],
    )
    assert plan["source"] == "human" and plan["member"] == seat["member"]
    with pytest.raises(CompetitionConflict):
        service.control(
            run["id"],
            "steer",
            revision,
            challenge_id=challenge["id"],
            directions=["stale"],
        )


def test_plan_migration_roundtrip():
    from alembic import command
    from alembic.config import Config
    from backend.persistence.database import Database

    command.downgrade(Config("alembic.ini"), "20261113_0019")
    command.upgrade(Config("alembic.ini"), "head")
    db = Database().configure()
    try:
        with db.connect() as conn:
            assert (
                conn.execute("SELECT count(*) AS n FROM competition_plans").fetchone()[
                    "n"
                ]
                == 0
            )
    finally:
        db.close()


def test_recall_does_not_hold_a_pool_connection_or_run_lock(planning, monkeypatch):
    from backend.persistence.database import Database

    service, run, challenge, seat, iid = planning
    single = Database(min_size=1, max_size=1).configure()
    original_db = service.state.db
    service.state.db = service.store.db = single
    service.state.config.runtime.graph_idle_empty_plans = 1

    def recall(_challenge):
        with single.connect() as conn:
            assert conn.execute("SELECT 1 AS n").fetchone()["n"] == 1
        return [{"tactic": "independent observation"}]

    monkeypatch.setattr(service, "_recall_tactics", recall)
    try:
        finish(service, run, seat, iid, "single-connection")
        assert service.store.challenges(run["id"])[0]["metadata"]["recall_before_exhausted"]
        assert service.store.recent_plans(challenge["id"])[0]["source"] == "policy"
    finally:
        service.state.db = service.store.db = original_db
        single.close()

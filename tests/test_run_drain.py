"""Plan V: drain-then-finish and the close-out observation fields.

``run.finished`` used to land before the instances were stopped, so a finished
run kept producing events for hours. These tests pin the ordering (drain ->
summary -> finished), the timeout/abandon accounting, the platform-closed
fast path and the terminal sweeper gate.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

from backend.platform.mapping import PlatformChallenge
from tests.test_competition_service_fixture import _new_fixture_service

pytestmark = pytest.mark.postgres


def _run_with_instances(tmp_path, *, count=2, suffix="drain"):
    challenges = [
        PlatformChallenge(
            external_id=f"c{index}",
            title=f"Drain {index}",
            category="web",
            description="drain fixture",
            remote=True,
        )
        for index in range(count)
    ]
    from backend.competition.fixture import FixturePlatform

    platform = FixturePlatform(challenges, remote_limit=count)
    db, service, state, _ops, workflow_id = _new_fixture_service(
        tmp_path, platform, suffix,
    )
    run_id = service.start(workflow_id, f"{suffix}-run")["run"]["id"]
    rows = service.store.challenges(run_id)
    with db.connect() as connection:
        for index, row in enumerate(rows):
            connection.execute(
                """INSERT INTO competition_instances
                   (challenge_id,run_id,external_id,state,owned,metadata,updated_at)
                   VALUES (%s,%s,%s,'ready',true,'{}'::jsonb,now())""",
                (row["id"], run_id, f"ext-{index}"),
            )
    return db, service, state, platform, run_id, rows


def _event_rows(db, run_id, kind):
    with db.connect() as connection:
        return connection.execute(
            "SELECT event_id,payload FROM competition_run_events "
            "WHERE run_id=%s AND kind=%s ORDER BY event_id",
            (run_id, kind),
        ).fetchall()


def _instance_states(db, run_id):
    with db.connect() as connection:
        return {
            row["state"] for row in connection.execute(
                "SELECT state FROM competition_instances WHERE run_id=%s", (run_id,),
            ).fetchall()
        }


def test_finish_run_drains_every_instance_before_finished(tmp_path):
    db, service, state, platform, run_id, rows = _run_with_instances(tmp_path)
    stopped: list[str] = []
    real_stop = platform.stop_instance

    def record_stop(external_id):
        stopped.append(external_id)
        return real_stop(external_id)

    platform.stop_instance = record_stop
    try:
        service._finish_run(service.store.get_run(run_id), reason="test")

        run = service.store.get_run(run_id)
        assert run["status"] == "finished"
        assert _instance_states(db, run_id) == {"stopped"}
        assert sorted(stopped) == ["ext-0", "ext-1"]
        summaries = _event_rows(db, run_id, "run.drain_summary")
        assert summaries, "drain must leave a durable summary"
        summary = summaries[-1]["payload"]
        assert summary["stopped"] == 2
        assert summary["abandoned"] == 0
        assert summary["timeout"] is False
        finished = _event_rows(db, run_id, "run.finished")
        assert finished
        assert summaries[-1]["event_id"] < finished[-1]["event_id"]
        with db.connect() as connection:
            post = connection.execute(
                "SELECT count(*) AS n FROM competition_run_events "
                "WHERE run_id=%s AND event_id > %s",
                (run_id, finished[-1]["event_id"]),
            ).fetchone()["n"]
        assert post == 0
        with db.connect() as connection:
            summary_event = connection.execute(
                "SELECT event_id,payload FROM competition_run_events "
                "WHERE run_id=%s AND kind='run.summary'", (run_id,),
            ).fetchone()
            assert summary_event["event_id"] < finished[-1]["event_id"]
            assert "exhausted_challenges" in summary_event["payload"]
        summary_json = service._run_summary(service.store.get_run(run_id))
        assert summary_json["post_finish_events"] == 0
        assert summary_json["drain_summary"]["stopped"] == 2
        assert summary_json["instances"]["stop_idempotent"] == 0
        path = (
            Path(state.artifact_root) / "exports" / "competition"
            / f"{run_id}-summary.json"
        )
        assert path.exists()
    finally:
        service.shutdown()
        db.close()


def test_platform_closed_abandons_without_waiting_for_the_platform(tmp_path):
    db, service, state, platform, run_id, rows = _run_with_instances(
        tmp_path, suffix="platform-closed",
    )
    calls: list[str] = []
    platform.stop_instance = lambda external_id: calls.append(external_id)
    try:
        service._close_run(
            service.store.get_run(run_id),
            reason="platform_closed",
            error="task ended",
        )

        assert service.store.get_run(run_id)["status"] == "finished"
        assert calls == []
        assert _instance_states(db, run_id) == {"stop_abandoned"}
        summary = _event_rows(db, run_id, "run.drain_summary")[-1]["payload"]
        assert summary["platform_closed"] is True
        assert summary["abandoned"] == 2
        assert summary["stopped"] == 0
    finally:
        service.shutdown()
        db.close()


def test_drain_budget_timeout_marks_instances_abandoned(tmp_path):
    db, service, state, platform, run_id, rows = _run_with_instances(
        tmp_path, suffix="drain-timeout",
    )
    state.config.runtime.run_drain_budget_seconds = 0.05
    release = threading.Event()
    platform.stop_instance = lambda external_id: release.wait(0.4)
    try:
        service._finish_run(service.store.get_run(run_id), reason="timeout")

        assert service.store.get_run(run_id)["status"] == "finished"
        assert _instance_states(db, run_id) == {"stop_abandoned"}
        summary = _event_rows(db, run_id, "run.drain_summary")[-1]["payload"]
        assert summary["timeout"] is True
        assert summary["abandoned"] == 2
        assert summary["elapsed_ms"] < 2000
    finally:
        release.set()
        time.sleep(0.3)
        service.shutdown()
        db.close()


def test_stop_retry_limit_abandons_and_terminal_runs_are_gated(tmp_path):
    db, service, state, platform, run_id, rows = _run_with_instances(
        tmp_path, count=1, suffix="retry-limit",
    )
    try:
        with db.connect() as connection:
            connection.execute(
                """UPDATE competition_instances
                   SET state='stop_pending',
                       metadata='{"stop_attempts": 3}'::jsonb,
                       updated_at=now()-interval '2 minutes'
                   WHERE run_id=%s""",
                (run_id,),
            )
        service._retry_pending_instance_stops()
        assert _instance_states(db, run_id) == {"stop_abandoned"}
        abandoned = _event_rows(db, run_id, "instance.stop_abandoned")
        assert abandoned and abandoned[-1]["payload"]["reason"].startswith(
            "stop_retry_limit",
        )

        service._finish_run(service.store.get_run(run_id), reason="test")
        with db.connect() as connection:
            connection.execute(
                "UPDATE competition_instances SET state='stop_pending',"
                " updated_at=now()-interval '2 minutes' WHERE run_id=%s",
                (run_id,),
            )
        service._sweeper_gated_runs.clear()
        service._retry_pending_instance_stops()

        gated = _event_rows(db, run_id, "sweeper.gated")
        assert gated, "a terminal run with a pending stop must raise sweeper.gated"
        assert gated[-1]["payload"]["status"] == "finished"
        assert gated[-1]["payload"]["pending"] == 1
        assert _instance_states(db, run_id) == {"stop_pending"}
    finally:
        service.shutdown()
        db.close()


def test_stop_abandoned_is_a_legal_instance_state(tmp_path):
    db, service, state, platform, run_id, rows = _run_with_instances(
        tmp_path, count=1, suffix="legal-state",
    )
    try:
        with db.connect() as connection:
            connection.execute(
                "UPDATE competition_instances SET state='stop_abandoned' WHERE run_id=%s",
                (run_id,),
            )
            row = connection.execute(
                "SELECT state FROM competition_instances WHERE run_id=%s", (run_id,),
            ).fetchone()
        assert row["state"] == "stop_abandoned"
    finally:
        service.shutdown()
        db.close()

"""Plan IV: park terminal state, convergence check, and the idle reaper.

The reference run left b36 running for 229 minutes with no seats because
parking never wrote ``projects.status`` and no scan reclaimed a project whose
Members were gone. These tests pin the terminal write, the explicit
re-dispatch, the stale-startup fence, the 30-second convergence check and the
``reap_idle_minutes`` scan against a real database and a real Orchestrator.
"""

from __future__ import annotations

import threading
import time

import pytest

from backend.blackboard import edge_store, graph_store
from backend.core.lifecycle import Lifecycle
from backend.core.state import AppState
from tests.helpers import write_mock_config

pytestmark = pytest.mark.postgres


@pytest.fixture
def state(tmp_path, monkeypatch):
    cfgdir = write_mock_config(tmp_path / "config")
    st = AppState(root=tmp_path, config_dir=cfgdir)
    st.pool.backend = "local"
    st.network.backend = "local"
    try:
        yield st
    finally:
        if st.orchestrator is not None:
            st.orchestrator.shutdown()
        st.close()


def _make_project(state, *, category="web", status="running", intent=True):
    with state.db.connect() as conn:
        pid = graph_store.create_project(
            conn, "Park fixture", "http://target", "capture the flag", category,
        )
        if status:
            graph_store.set_status(conn, pid, status)
        if intent:
            edge_store.create_intent(conn, pid, ["origin"], "keep working", "diamond")
    return pid


def _competition_link(state, pid, *, run_id="run-park", challenge_id="ch-park"):
    """Link the project to an active run so the competition reaper can see it."""

    with state.db.connect() as conn:
        conn.execute(
            """INSERT INTO workflows
               (id,source,name,spec_json,spec_digest,status,confirmed_digest,created_at,updated_at)
               VALUES (%s,'fixture','fixture','{}'::jsonb,'digest','confirmed','digest',now(),now())""",
            (f"wf-{run_id}",),
        )
        conn.execute(
            """INSERT INTO competition_runs
               (id,workflow_id,identity_key,idempotency_key,status,config_snapshot)
               VALUES (%s,%s,%s,%s,'running','{}'::jsonb)""",
            (run_id, f"wf-{run_id}", f"identity-{run_id}", f"idem-{run_id}"),
        )
        conn.execute(
            """INSERT INTO competition_challenges
               (id,identity_key,external_id,run_id,project_id,state)
               VALUES (%s,%s,%s,%s,%s,'solving')""",
            (challenge_id, f"identity-{run_id}", "a-park", run_id, pid),
        )
        conn.execute(
            "INSERT INTO competition_run_challenges (run_id,challenge_id) VALUES (%s,%s)",
            (run_id, challenge_id),
        )
    return run_id, challenge_id


class _Member:
    """Minimal Member surface used by park: stop + the cancel event."""

    def __init__(self, name="pearl", *, stubborn=False):
        self.name = name
        self._stop = threading.Event()
        self.stopped = False
        self.stubborn = stubborn

    def stop(self):
        self.stopped = True
        if not self.stubborn:
            self._stop.set()


def _events(state, project_id):
    return [entry["event"] for entry in state.logger.read_log("project", project_id, None)]


def _lifecycle_status(state, project_id):
    return Lifecycle(state.db).status(project_id)


def test_park_project_writes_terminal_status_and_releases_everything(state):
    from backend.core.orchestrator import Orchestrator

    pid = _make_project(state)
    orch = Orchestrator(state, max_workers=1)
    member = _Member()
    with orch._lock:
        orch._members[pid] = {member.name: member}
    assert orch._ensure_project_lease(pid) is True

    result = orch.park_project(pid, "reclaimed")

    assert result["status"] == "parked"
    assert _lifecycle_status(state, pid) == "parked"
    with state.db.connect() as conn:
        row = graph_store.get_project_row(conn, pid)
    assert row["runtime_phase"] == "parked"
    assert row["runtime_error"] == "reclaimed"
    assert row["engine_owner"] is None
    assert row["lease_owner"] is None
    assert member.stopped and member._stop.is_set()
    assert pid in orch._park_settle_checks
    assert "project_parked" in _events(state, pid)
    orch.shutdown()


def test_parked_project_routes_a_new_dispatch_through_resume(state):
    from backend.core.orchestrator import Orchestrator

    pid = _make_project(state)
    orch = Orchestrator(state, max_workers=1)
    orch.park_project(pid, "reclaimed")
    resumed: list[str] = []
    orch.resume_project = lambda project_id: resumed.append(project_id)

    orch.start_project_async(pid)
    deadline = time.time() + 5
    while not resumed and time.time() < deadline:
        time.sleep(0.02)

    assert resumed == [pid]
    assert _lifecycle_status(state, pid) == "parked"  # the stub never flips it
    orch.shutdown()


def test_stale_startup_future_cannot_resurrect_a_parked_project(state):
    from backend.core.orchestrator import Orchestrator

    pid = _make_project(state)
    orch = Orchestrator(state, max_workers=1)
    stale_epoch = orch._park_epochs.get(pid, 0)
    orch.park_project(pid, "reclaimed")

    orch._run_project_startup(pid, True, stale_epoch)

    assert _lifecycle_status(state, pid) == "parked"
    orch.shutdown()


def test_lifecycle_allows_parked_round_trip(state):
    pid = _make_project(state, status=None)
    lifecycle = Lifecycle(state.db)

    assert lifecycle.transition(pid, "running") == "running"
    assert lifecycle.transition(pid, "parked") == "parked"
    assert lifecycle.transition(pid, "running") == "running"
    assert lifecycle.transition(pid, "parked") == "parked"
    assert lifecycle.transition(pid, "stopped") == "stopped"


def test_stop_project_closes_a_parked_project(state):
    from backend.core.orchestrator import Orchestrator

    pid = _make_project(state)
    orch = Orchestrator(state, max_workers=1)
    orch.park_project(pid, "reclaimed")
    orch.stop_project(pid)

    assert _lifecycle_status(state, pid) == "stopped"
    orch.shutdown()


def test_reaper_parks_a_running_project_without_seats(state):
    from backend.core.orchestrator import Orchestrator

    pid = _make_project(state)
    run_id, challenge_id = _competition_link(state, pid)
    state.competition_engine_owner = "fixture-engine"
    with state.db.connect() as conn:
        conn.execute(
            "UPDATE facts SET created_at = now() - interval '40 minutes' WHERE project_id=%s",
            (pid,),
        )
    orch = Orchestrator(state, max_workers=1)
    with state.db.connect() as conn:
        summaries = graph_store.project_summaries(conn)

    orch._reap_idle_projects(summaries)

    assert _lifecycle_status(state, pid) == "parked"
    assert "project_reaped" in _events(state, pid)
    with state.db.connect() as conn:
        reaped = conn.execute(
            "SELECT payload FROM competition_run_events WHERE run_id=%s AND kind='project.reaped'",
            (run_id,),
        ).fetchall()
    assert reaped and reaped[0]["payload"]["challenge_id"] == challenge_id
    assert reaped[0]["payload"]["idle_minutes"] >= 15
    orch.shutdown()


def test_reaper_leaves_a_project_with_a_live_member_alone(state):
    from backend.core.orchestrator import Orchestrator

    pid = _make_project(state)
    _competition_link(state, pid)
    state.competition_engine_owner = "fixture-engine"
    with state.db.connect() as conn:
        conn.execute(
            "UPDATE facts SET created_at = now() - interval '40 minutes' WHERE project_id=%s",
            (pid,),
        )
    orch = Orchestrator(state, max_workers=1)
    with orch._lock:
        orch._members[pid] = {"pearl": _Member()}
    with state.db.connect() as conn:
        summaries = graph_store.project_summaries(conn)

    orch._reap_idle_projects(summaries)

    assert _lifecycle_status(state, pid) == "running"
    orch.shutdown()


def test_park_settle_check_records_success_after_thirty_seconds(state):
    from backend.core.orchestrator import Orchestrator

    pid = _make_project(state)
    orch = Orchestrator(state, max_workers=1)
    orch.park_project(pid, "reclaimed")
    with orch._lock:
        orch._park_settle_checks[pid]["due"] = 0

    orch._process_park_settle_checks()

    settled = [
        entry for entry in state.logger.read_log("project", pid, None)
        if entry["event"] == "project_park_settled"
    ]
    assert settled and settled[-1]["settled"] is True
    assert pid not in orch._park_settle_checks
    orch.shutdown()


def test_park_settle_check_retries_once_then_reports_failure(state):
    from backend.core.orchestrator import Orchestrator

    pid = _make_project(state)
    orch = Orchestrator(state, max_workers=1)
    stubborn = _Member(stubborn=True)
    with orch._lock:
        orch._members[pid] = {stubborn.name: stubborn}
    orch.park_project(pid, "reclaimed")
    assert "member_join_timeout" in _events(state, pid)

    with orch._lock:
        orch._park_settle_checks[pid]["due"] = 0
    orch._process_park_settle_checks()
    assert pid in orch._park_settle_checks  # first failure schedules the retry
    with orch._lock:
        orch._park_settle_checks[pid]["due"] = 0
    orch._process_park_settle_checks()

    settled = [
        entry for entry in state.logger.read_log("project", pid, None)
        if entry["event"] == "project_park_settled"
    ]
    assert settled and settled[-1]["settled"] is False
    assert settled[-1]["attempts"] == 2
    orch.shutdown()

def test_tick_does_not_redispatch_a_parked_project(state):
    from backend.core.orchestrator import Orchestrator

    pid = _make_project(state)
    scripts = {
        name: [{"action": "done", "reason": "should not start"}]
        for name in (
            "amber", "agate", "topaz", "sugilite", "aventurine",
            "pearl", "sapphire", "jade", "obsidian", "opal",
        )
    }
    orch = Orchestrator(state, max_workers=1, scripts=scripts)
    orch.park_project(pid, "reclaimed")

    orch._tick()

    with orch._lock:
        assert not orch._futures.get(pid)
        assert not orch._members.get(pid)
    assert _lifecycle_status(state, pid) == "parked"
    orch.shutdown()


def test_parked_project_resume_transitions_status_back_to_running(state):
    from backend.core.orchestrator import Orchestrator

    pid = _make_project(state)
    state.config.runtime.sandbox_backend = "local"
    state.limiter.max_concurrent_tasks = 1
    orch = Orchestrator(state, max_workers=1)
    assert orch._ensure_project_lease(pid) is True
    assert state.limiter.acquire(pid) is True
    state.pool.get(pid, "jade")
    orch.park_project(pid, "reclaimed")
    assert _lifecycle_status(state, pid) == "parked"
    # The sandbox bootstrap is not what this test is pinning: replace it with
    # no-ops so the park -> resume state machine is exercised end to end.
    orch.projects.ensure_dirs = lambda project_id: None
    orch.projects.start_challenge_env = lambda project_id: None
    orch.resources.preflight_project = lambda project_id, env=None: None
    orch._ensure_curator = lambda project_id: None
    orch._dispatch_project = lambda project_id: None
    orch._set_runtime_phase = lambda *args, **kwargs: None

    orch.start_project_async(pid)
    deadline = time.time() + 5
    while _lifecycle_status(state, pid) != "running" and time.time() < deadline:
        time.sleep(0.02)

    assert _lifecycle_status(state, pid) == "running"
    orch.shutdown()
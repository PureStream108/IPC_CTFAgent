from datetime import datetime, timedelta, timezone

import pytest

from backend.competition.plans import progress_metadata
from backend.competition.policy import Challenge, plan_assignments

NOW = datetime(2026, 11, 15, tzinfo=timezone.utc)
SIG = {"facts": 2, "intents": 0, "flags": 0}


def test_six_empty_tasks_and_report_end_dedup():
    meta = {"progress_sig": SIG}
    for n in range(6):
        meta = progress_metadata(meta, SIG, now=NOW.isoformat(), task_id=str(n))
        meta = progress_metadata(meta, SIG, now=NOW.isoformat(), task_id=str(n))
    assert meta["idle_plans"] == 6
    assert meta["idle_since"] == NOW.isoformat()


@pytest.mark.parametrize("signal", ["facts", "intents", "flags"])
def test_any_signal_growth_resets_idle(signal):
    meta = {"progress_sig": SIG, "idle_plans": 5, "idle_since": NOW.isoformat()}
    after = {**SIG, signal: SIG[signal] + 1}
    result = progress_metadata(meta, after, now=NOW.isoformat())
    assert result["idle_plans"] == 0 and result["idle_since"] is None
    assert result["progress_sig"] == after


def test_interleaved_report_helper_and_end_count_once():
    meta = {"progress_sig": SIG}
    for task in ("primary", "helper", "primary"):
        meta = progress_metadata(meta, SIG, now=NOW.isoformat(), task_id=task)
    assert meta["idle_plans"] == 2


def test_long_job_exempts_only_this_round():
    meta = progress_metadata(
        {"progress_sig": SIG, "idle_plans": 4}, SIG, now=NOW.isoformat(), exempt=True
    )
    assert meta["idle_plans"] == 4
    assert progress_metadata(meta, SIG, now=NOW.isoformat())["idle_plans"] == 5


@pytest.mark.parametrize("state,exhausted", [("exhausted", False), ("ready", True)])
def test_exhausted_never_scheduled_or_parked(state, exhausted):
    c = Challenge(
        "dead",
        "web",
        NOW,
        state=state,
        exhausted=exhausted,
        first_assigned_at=NOW - timedelta(hours=2),
    )
    assert (
        plan_assignments([c], occupied_members=set(), remote_capacity=1, now=NOW) == []
    )


def test_live_plan_prefers_owner_and_falls_back_when_busy():
    c = Challenge("live", "web", NOW, plan_owner="jade")
    plan = plan_assignments([c], occupied_members=set(), remote_capacity=1, now=NOW)
    assert plan[0].member == "jade"
    plan = plan_assignments([c], occupied_members={"jade"}, remote_capacity=1, now=NOW)
    assert plan[0].member != "jade"


def test_fresh_challenge_does_not_consume_another_plans_owner():
    fresh = Challenge("fresh", "web", NOW, score=1000)
    bound = Challenge("bound", "web", NOW, score=10, plan_owner="amber")
    plans = plan_assignments(
        [fresh, bound],
        occupied_members=set(),
        remote_capacity=1,
        now=NOW,
        available_members=["amber", "agate"],
    )
    assert next(p for p in plans if p.challenge_id == "bound").member == "amber"
    assert next(p for p in plans if p.challenge_id == "fresh").member == "agate"

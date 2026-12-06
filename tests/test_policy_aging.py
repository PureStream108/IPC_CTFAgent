"""Fairness regression for the CTF queue.

The reference run parked 18 challenges, only 3 were ever dispatched again, and
15 waited out the whole window. The cause was two-fold: the aging clock was fed
by a timestamp the platform sync rewrote (so age was always zero), and
parked_rank was the first sort key (so a retried challenge never outranked a
fresh one).
"""

from __future__ import annotations


from datetime import datetime, timedelta, timezone

from backend.competition.policy import (
    Challenge,
    aging_multiplier,
    plan_assignments,
    value_density,
    waited_minutes,
)

NOW = datetime(2026, 11, 12, 23, 0, tzinfo=timezone.utc)


def _challenge(
    challenge_id: str,
    *,
    score: float = 300.0,
    difficulty: str = "medium",
    first_seen_minutes: int = 0,
    ready_minutes: int = 0,
    attempts: int = 0,
    parked_rank: int = 0,
    parked_minutes: int | None = None,
    retry_minutes: int | None = None,
    members: tuple[str, ...] = (),
) -> Challenge:
    return Challenge(
        challenge_id,
        "web",
        NOW - timedelta(minutes=ready_minutes),
        remote=False,
        members=members,
        state="ready",
        score=score,
        difficulty=difficulty,
        attempts=attempts,
        parked_rank=parked_rank,
        parked_at=(
            NOW - timedelta(minutes=parked_minutes) if parked_minutes is not None else None
        ),
        retry_at=(
            NOW + timedelta(minutes=retry_minutes) if retry_minutes is not None else None
        ),
        first_seen_at=(
            NOW - timedelta(minutes=first_seen_minutes) if first_seen_minutes else None
        ),
    )


def test_waited_minutes_prefers_first_seen_over_ready_at():
    # ready_at was just refreshed by a sync; first_seen knows the real age
    challenge = _challenge("a", ready_minutes=0, first_seen_minutes=300)

    assert waited_minutes(challenge, NOW) == 300


def test_waited_minutes_falls_back_to_ready_at():
    challenge = _challenge("a", ready_minutes=45)

    assert waited_minutes(challenge, NOW) == 45


def test_aging_multiplier_grows_with_wait_and_is_capped():
    fresh = _challenge("fresh", first_seen_minutes=0)
    aged = _challenge("aged", first_seen_minutes=240)
    ancient = _challenge("ancient", first_seen_minutes=60 * 24)

    assert aging_multiplier(fresh, NOW, aging_per_hour=0.25) == 1.0
    assert aging_multiplier(aged, NOW, aging_per_hour=0.25) == 2.0
    assert aging_multiplier(aged, NOW, aging_per_hour=0.25, max_multiplier=1.5) == 1.5
    assert aging_multiplier(ancient, NOW, aging_per_hour=0.25, max_multiplier=3.0) == 3.0


def test_value_density_follows_the_first_seen_clock():
    aged = _challenge("aged", score=300, first_seen_minutes=240)
    fresh = _challenge("fresh", score=300, first_seen_minutes=0)

    assert value_density(aged, NOW, aging_per_hour=0.25) == 2 * value_density(
        fresh, NOW, aging_per_hour=0.25
    )


def test_starved_challenge_preempts_a_richer_fresh_one():
    starved = _challenge(
        "starved", score=100, difficulty="easy", first_seen_minutes=200,
        parked_rank=4, parked_minutes=120, retry_minutes=-60,
    )
    fresh = _challenge("fresh", score=900, difficulty="medium", first_seen_minutes=0)

    plans = plan_assignments(
        [fresh, starved],
        occupied_members=set(),
        remote_capacity=0,
        now=NOW,
        local_capacity=1,
        available_members=["amber"],
        aging_fix=True,
        starvation_minutes=120,
    )

    assert [plan.challenge_id for plan in plans] == ["starved"]


def test_cooling_retry_still_sorts_last():
    cooling = _challenge(
        "cooling", score=900, first_seen_minutes=200, parked_rank=1,
        parked_minutes=10, retry_minutes=5,
    )
    fresh = _challenge("fresh", score=100, first_seen_minutes=0)

    plans = plan_assignments(
        [cooling, fresh],
        occupied_members=set(),
        remote_capacity=0,
        now=NOW,
        local_capacity=1,
        available_members=["amber"],
        aging_fix=True,
        starvation_minutes=120,
    )

    assert [plan.challenge_id for plan in plans] == ["fresh"]


def test_legacy_ordering_is_unchanged_without_the_flag():
    parked = _challenge("parked", score=900, parked_rank=2, first_seen_minutes=300)
    fresh = _challenge("fresh", score=100, first_seen_minutes=0)

    plans = plan_assignments(
        [parked, fresh],
        occupied_members=set(),
        remote_capacity=0,
        now=NOW,
        local_capacity=1,
        available_members=["amber"],
    )

    assert [plan.challenge_id for plan in plans] == ["fresh"]

def test_retry_below_quota_outranks_a_richer_fresh_target():
    retried = _challenge(
        "retried", score=100, difficulty="easy", attempts=1,
        parked_rank=1, parked_minutes=30, retry_minutes=-5,
    )
    fresh = _challenge("fresh", score=900, difficulty="medium", first_seen_minutes=0)

    plans = plan_assignments(
        [fresh, retried],
        occupied_members=set(),
        remote_capacity=0,
        now=NOW,
        local_capacity=1,
        available_members=["amber"],
        aging_fix=True,
        attempt_quota=2,
    )

    assert [plan.challenge_id for plan in plans] == ["retried"]


def test_exhausted_quota_drops_back_behind_fresh_work():
    exhausted = _challenge(
        "exhausted", score=900, difficulty="easy", attempts=2,
        parked_rank=1, parked_minutes=30, retry_minutes=-5,
    )
    fresh = _challenge("fresh", score=100, difficulty="hard", first_seen_minutes=0)

    plans = plan_assignments(
        [exhausted, fresh],
        occupied_members=set(),
        remote_capacity=0,
        now=NOW,
        local_capacity=1,
        available_members=["amber"],
        aging_fix=True,
        attempt_quota=2,
    )

    assert [plan.challenge_id for plan in plans] == ["fresh"]


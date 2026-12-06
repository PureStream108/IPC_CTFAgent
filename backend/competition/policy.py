from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta

from backend.core.config import MEMBER_NAMES

CHALLENGE_DURATION = timedelta(hours=5)
WP_DURATION = timedelta(minutes=10)
SYNC_INTERVAL_SECONDS = 120

_DIFFICULTY_RANK = {"easy": 0, "medium": 1, "hard": 2}

_EXPECTED_MINUTES = {"easy": 8.0, "medium": 25.0, "hard": 60.0}
_DEFAULT_MINUTES = 30.0

_HARD_WINDOW_FRACTION = 0.35

@dataclass(frozen=True)
class Challenge:
    id: str
    category: str
    ready_at: datetime
    remote: bool = False
    instance_ready: bool = False
    first_assigned_at: datetime | None = None
    attempt_started_at: datetime | None = None
    deadline_at: datetime | None = None
    members: tuple[str, ...] = ()
    state: str = "ready"
    solve_count: int | None = None
    difficulty: str | None = None
    score: float | None = None
    attempts: int = 0
    retry_at: datetime | None = None
    # 0 = never parked. A parked challenge gets a monotonically increasing rank
    # so every fresh challenge is scheduled before any retried one, and among
    # retried ones the oldest park goes first.
    parked_rank: int = 0
    parked_at: datetime | None = None
    # When the run first saw this challenge. Immutable: the aging clock, unlike
    # ready_at (rewritten by every platform sync until 2026-11).
    first_seen_at: datetime | None = None
    idle_plans: int = 0
    exhausted: bool = False
    plan_owner: str | None = None


@dataclass(frozen=True)
class Assignment:
    member: str
    challenge_id: str
    role: str
    needs_instance: bool = False


def expected_minutes(challenge: Challenge) -> float:
    """How long one challenge of this band is expected to hold its slot."""

    return _EXPECTED_MINUTES.get((challenge.difficulty or "").strip().lower(), _DEFAULT_MINUTES)


def waited_minutes(challenge: Challenge, now: datetime) -> int:
    """Minutes since the run first saw this challenge.

    The starvation clock must come from an immutable source: ready_at used to be
    rewritten by every platform sync, so this age stayed zero and the aging
    bonus below never applied.
    """

    anchor = challenge.first_seen_at or challenge.ready_at
    return max(0, int((now - anchor).total_seconds() // 60))


def aging_multiplier(
    challenge: Challenge,
    now: datetime,
    *,
    aging_per_hour: float = 0.05,
    max_multiplier: float = 0.0,
) -> float:
    """Priority bonus for time spent waiting, optionally capped."""

    waited_hours = waited_minutes(challenge, now) / 60.0
    factor = 1.0 + max(0.0, float(aging_per_hour)) * waited_hours
    if max_multiplier and max_multiplier > 1.0:
        factor = min(factor, float(max_multiplier))
    return factor


def value_density(
    challenge: Challenge,
    now: datetime,
    *,
    aging_per_hour: float = 0.05,
    aging_max_multiplier: float = 0.0,
) -> float:
    """Points per expected minute, with an aging bonus and an attempt penalty.

    This is the reason a 24-point-per-minute medium target outranks a
    five-hour hard one: the queue is spending a scarce remote slot, and what
    that slot returns is points divided by the time it holds.  The aging term
    keeps a low-value target from being starved forever, which is what
    happened to the last five medium challenges of the reference run.
    """

    difficulty = (challenge.difficulty or "").strip().lower()
    if challenge.score is None or challenge.score <= 0:
        return 1e-3 * (3 - _DIFFICULTY_RANK.get(difficulty, 3))
    density = float(challenge.score) / expected_minutes(challenge)
    if challenge.attempts:
        density /= 1 + int(challenge.attempts)
    return density * aging_multiplier(
        challenge, now, aging_per_hour=aging_per_hour, max_multiplier=aging_max_multiplier
    )


_SWEEP_HARD_PENALTY = 0.1


def _is_sweepable(challenge: Challenge) -> bool:
    """Sweep work: everything whose band is not explicitly hard."""

    return (challenge.difficulty or "").strip().lower() != "hard"


def _priority(
    challenge: Challenge,
    now: datetime,
    phase: str,
    *,
    aging_per_hour: float = 0.05,
    aging_max_multiplier: float = 0.0,
) -> float:
    density = value_density(
        challenge, now,
        aging_per_hour=aging_per_hour,
        aging_max_multiplier=aging_max_multiplier,
    )
    if phase != "assault" and not _is_sweepable(challenge):
        return density * _SWEEP_HARD_PENALTY
    return density


def phase_for(now: datetime, started_at: datetime | None, ends_at: datetime | None) -> str:
    """sweep until the tail of the window, then assault.

    Sweep spends the open slot on work that is likely to finish; assault is
    the last stretch where a long target is the only thing left worth trying.
    """

    if started_at is None or ends_at is None or ends_at <= started_at:
        return "sweep"
    span = (ends_at - started_at).total_seconds()
    remaining = (ends_at - now).total_seconds()
    threshold = round(span * _HARD_WINDOW_FRACTION)
    return "assault" if remaining <= threshold else "sweep"


def plan_assignments(
    challenges: list[Challenge], *, occupied_members: set[str],
    remote_capacity: int, now: datetime, local_capacity: int = 10,
    available_members: Iterable[str] | None = None,
    phase: str = "sweep",
    remaining_seconds: float | None = None,
    aging_fix: bool = False,
    aging_per_hour: float = 0.05,
    aging_max_multiplier: float = 0.0,
    starvation_minutes: int = 0,
    attempt_quota: int = 0,
) -> list[Assignment]:
    """Pure policy; the store rechecks leases and capacity when committing.

    needs_instance assignments reserve a seat, not a started five-hour timer.
    The caller must prepare the instance before committing the first solve.
    WP owners must appear in occupied_members even though they are not solvers.
    """
    if now.tzinfo is None:
        raise ValueError("scheduler timestamps must be timezone aware")
    if remote_capacity < 0 or local_capacity < 0:
        raise ValueError("capacity must not be negative")
    occupied = set(occupied_members)
    for challenge in challenges:
        occupied.update(challenge.members)
        if len(challenge.members) > 2:
            raise ValueError("a challenge cannot have more than two solvers")
    if available_members is None:
        member_order = list(MEMBER_NAMES)
    else:
        allowed = set(available_members)
        unknown = allowed.difference(MEMBER_NAMES)
        if unknown:
            raise ValueError(f"unknown Member identities: {sorted(unknown)}")
        member_order = [name for name in MEMBER_NAMES if name in allowed]
    free = [name for name in member_order if name not in occupied]
    ready_now = [
        c for c in challenges
        if c.state in {"ready", "solving"}
        and not c.exhausted
        and (c.deadline_at is None or c.deadline_at > now)
    ]
    eligible = [c for c in ready_now if c.retry_at is None or c.retry_at <= now]
    # Tail opening: when only parked work is left, a challenge still inside its
    # cooldown may use a window that would otherwise end while it waits. This
    # is deliberately gated on "no fresh challenge at all" so a retried target
    # never competes with an untried one.
    if remaining_seconds is not None and not any(c.parked_rank == 0 for c in eligible):
        late = [
            c for c in ready_now
            if c.retry_at is not None and c.retry_at > now and c.parked_rank > 0
            and remaining_seconds > expected_minutes(c) * 1.2 * 60.0
        ]
        if late:
            eligible.extend(late)
    running_local = sum(bool(c.members) and not c.remote for c in challenges)
    running_remote = sum(bool(c.members) and c.remote for c in challenges)
    available_local = max(0, local_capacity - running_local)
    available_remote = max(0, remote_capacity - running_remote)
    candidates = [c for c in eligible if not c.members]
    if phase == "assault" and remaining_seconds is not None:
        fitting = [
            c for c in candidates
            if remaining_seconds >= expected_minutes(c) * 1.5 * 60.0
        ]
        if fitting:
            candidates = fitting
    if aging_fix:
        def _key(c: Challenge) -> tuple:
            """Cooling -> starvation -> value -> tie-breakers.

            Two behaviours are deliberate: a challenge whose retry is not due
            yet sorts last, and one that has waited past the starvation gate
            outranks every fresh target regardless of score. That gate is what
            parked_rank used to prevent -- as the first sort key it pushed every
            retried challenge behind every fresh one for the whole window.
            """

            waited = waited_minutes(c, now)
            starving = bool(starvation_minutes) and waited >= starvation_minutes
            # The quota floor covers parked work: a challenge that has already
            # been tried and is still under its quota outranks fresh work, so a
            # retry is guaranteed to happen instead of losing to a new arrival
            # every tick.
            retried = c.parked_at is not None or bool(c.parked_rank) or bool(c.attempts)
            if attempt_quota and retried:
                # 0: retry still owed, 2: quota spent, 1: fresh work sits between
                quota_tier = 0 if int(c.attempts) < attempt_quota else 2
            else:
                quota_tier = 1
            return (
                0 if (c.retry_at is None or c.retry_at <= now) else 1,
                0 if starving else 1,
                quota_tier,
                0.0 if starving else -_priority(
                    c, now, phase,
                    aging_per_hour=aging_per_hour,
                    aging_max_multiplier=aging_max_multiplier,
                ),
                c.attempts,
                -(c.solve_count if c.solve_count is not None else -1),
                0 if c.remote else 1,
                c.parked_at or c.ready_at,
                c.id,
            )

        candidates.sort(key=_key)
    else:
        candidates.sort(key=lambda c: (
            c.parked_rank,
            -_priority(c, now, phase),
            c.attempts,
            -(c.solve_count if c.solve_count is not None else -1),
            0 if c.remote else 1,
            c.parked_at or c.ready_at,
            c.id,
        ))
    result: list[Assignment] = []
    assigned: set[str] = set()
    reserved_owners: dict[str, str] = {}
    for candidate in candidates:
        has_capacity = available_remote > 0 if candidate.remote else available_local > 0
        if candidate.plan_owner in free and has_capacity:
            reserved_owners.setdefault(candidate.plan_owner, candidate.id)
    for challenge in candidates:
        if not free:
            break
        needs_instance = challenge.remote and not challenge.instance_ready
        if challenge.remote:
            if available_remote <= 0:
                if reserved_owners.get(challenge.plan_owner) == challenge.id:
                    reserved_owners.pop(challenge.plan_owner, None)
                continue
        elif available_local <= 0:
            # A full local task queue says nothing about the remote container
            # quota: stop only local candidates and keep scanning, otherwise a
            # local backlog silently blocks every remote challenge that could
            # still start.
            continue
        owner = challenge.plan_owner
        if owner in free and reserved_owners.get(owner) == challenge.id:
            member = owner
        else:
            alternatives = [m for m in free if m not in reserved_owners]
            if not alternatives:
                continue
            member = alternatives[0]
        free.remove(member)
        reserved_owners.pop(member, None)
        result.append(Assignment(member, challenge.id, "primary", needs_instance))
        assigned.add(challenge.id)
        if challenge.remote:
            available_remote -= 1
        else:
            available_local -= 1
    startable_left = any(
        c.id not in assigned
        and not c.members
        and ((c.remote and available_remote > 0) or (not c.remote and available_local > 0))
        for c in candidates
    )
    helpers = [c for c in eligible if len(c.members) == 1 and c.id not in assigned]
    helpers.sort(key=lambda c: (c.first_assigned_at or c.ready_at, c.id))
    pentest_helpers = [c for c in helpers if c.category == "pentest"]
    other_helpers = [c for c in helpers if c.category != "pentest"]
    helped: set[str] = set()
    for challenge in pentest_helpers:
        if not free:
            break
        result.append(Assignment(free.pop(0), challenge.id, "helper"))
        helped.add(challenge.id)
    if len(eligible) < 10 or not startable_left:
        for challenge in other_helpers:
            if not free:
                break
            result.append(Assignment(free.pop(0), challenge.id, "helper"))
            helped.add(challenge.id)
    return result

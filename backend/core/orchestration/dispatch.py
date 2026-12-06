from __future__ import annotations

import re
from collections import deque
from time import monotonic
from typing import Any

from psycopg.types.json import Jsonb

from backend.blackboard import edge_store, graph_store
from backend.core.curator import SUGILITE, is_curator_project
from backend.core.orchestration.support import (
    ReasonCheckpoint,
    _recovery_logger,
)
from backend.sandbox.errors import SandboxStartupError


class ProjectDispatchMixin:
    """Intent scheduling, retry backoff, recovery and completed-future reconciliation.

    Uses the facade-owned state and locks; do not instantiate separately.
    """

    def _startup_in_progress(self, project_id: str) -> bool:
        with self._lock:
            return project_id in self._startup_project_ids

    def _acquire_task(self, project_id: str) -> bool:
        if self._competition_project(project_id):
            return self.resources.acquire_coordinated_task(project_id)
        return self.resources.acquire_task(project_id)

    def startup_in_progress(self, project_id: str) -> bool:
        """Public read-only view for the competition coordinator."""
        return self._startup_in_progress(project_id)

    def _submit_redispatch(self, project_id: str) -> None:
        with self._lock:
            if project_id in self._startup_project_ids:
                return
            self._startup_project_ids.add(project_id)
        try:
            future = self.startup_executor.submit(self._redispatch_project, project_id)
        except Exception:
            with self._lock:
                self._startup_project_ids.discard(project_id)
            raise
        with self._lock:
            self._startup_futures[project_id] = future

    def _redispatch_project(self, project_id: str) -> None:
        try:
            if self.lifecycle.status(project_id) != "running":
                return
            self._dispatch_project(project_id)
        except Exception as exc:
            _recovery_logger.debug('Error handled in _redispatch_project', exc_info=True)
            self.state.logger.project(
                "project_redispatch_failed",
                project_id,
                error=f"{type(exc).__name__}: {exc}",
            )
        finally:
            with self._lock:
                self._startup_project_ids.discard(project_id)
                self._startup_futures.pop(project_id, None)

    def _competition_project_ownership(
        self, conn
    ) -> tuple[set[str], set[str]]:
        """Partition competition-linked projects into active vs. terminal (T4).

        ``active`` projects are owned by a live competition run through the
        coordinator; the generic recovery loop must leave them alone. ``terminal``
        projects are linked only to runs that have stopped or finished - a graph
        status still reading ``running`` there is stale, and resurrecting a
        session is the stop-then-restart bug. Any query failure (an old schema
        opened before the additive patch) returns empty sets, preserving the
        prior fail-open behaviour rather than blocking recovery outright.
        """
        active: set[str] = set()
        terminal: set[str] = set()
        try:
            for row in conn.execute(
                """SELECT c.project_id,
                          bool_or(r.status NOT IN ('finished','stopped')) AS has_active
                   FROM competition_challenges c
                   JOIN competition_run_challenges rc ON rc.challenge_id=c.id
                   JOIN competition_runs r ON r.id=rc.run_id
                   WHERE c.project_id IS NOT NULL
                   GROUP BY c.project_id"""
            ).fetchall():
                if row["has_active"]:
                    active.add(row["project_id"])
                else:
                    terminal.add(row["project_id"])
        except Exception:
            _recovery_logger.debug('Error handled in _competition_project_ownership', exc_info=True)
            return set(), set()
        return active, terminal

    def _schedule_running_recovery(self, project_id: str) -> None:
        with self._lock:
            if project_id in self._startup_project_ids:
                return
            self._startup_project_ids.add(project_id)
        try:
            future = self.startup_executor.submit(self._recover_running_project, project_id)
        except Exception as exc:
            _recovery_logger.debug('Error handled in _schedule_running_recovery', exc_info=True)
            with self._lock:
                self._startup_project_ids.discard(project_id)
            self._mark_project_startup_failure(
                project_id,
                SandboxStartupError(
                    f"startup executor rejected recovery: {exc}",
                    operation="schedule project recovery",
                ),
                event="project_recovery_schedule_failed",
            )
            return
        with self._lock:
            self._startup_futures[project_id] = future

    def _recover_running_project(self, project_id: str) -> None:
        try:
            # A park can land between the scan and this future: never recover a
            # project the scheduler has already released.
            if self.lifecycle.status(project_id) != "running":
                return
            if not self._ensure_project_lease(project_id):
                return
            if not self._acquire_task(project_id):
                self._queue_project(project_id)
                self._set_runtime_phase(project_id, "queued_capacity")
                self._release_project_lease(project_id)
                return
            self._set_runtime_phase(project_id, "recovering_workspace")
            self.projects.ensure_dirs(project_id)
            challenge_env = self.projects.start_challenge_env(project_id)
            if challenge_env is not None and not challenge_env.started:
                raise challenge_env.startup_error or SandboxStartupError(
                    challenge_env.error or "challenge environment recovery failed",
                    operation="recover challenge environment",
                )
            with self.state.db.connect() as connection:
                edge_store.expire_workers(
                    connection,
                    self.state.config.runtime.intent_timeout,
                    project_id,
                )
            self._set_runtime_phase(project_id, "recovering_preflight")
            self.resources.preflight_project(project_id)
            self._ensure_curator(project_id)
            self._set_runtime_phase(project_id, "recovering_dispatch")
            self._dispatch_project(project_id)
            if self.lifecycle.status(project_id) in {"parked", "solved", "completed", "stopped", "timeout", "failed", "infra_error"}:
                self.stop_project(project_id)
                return
            self._set_runtime_phase(project_id, "ready")
            self.state.logger.project(
                "project_recovered", project_id, instance=self.state.instance_id
            )
        except Exception as exc:
            _recovery_logger.debug('Error handled in _recover_running_project', exc_info=True)
            self._mark_project_startup_failure(
                project_id,
                exc,
                event="project_recovery_failed",
            )
        finally:
            with self._lock:
                self._startup_project_ids.discard(project_id)
                self._startup_futures.pop(project_id, None)

    def _dispatch_project(self, project_id: str) -> int:
        """Start every open intent that has an idle Member, and return how many.

        The count is what tells a caller (project start above all) that the
        project already owns work worth running; it must not be read as "the
        project is healthy".
        """

        started = 0
        with self._lock:
            project_tasks = {k: f for k, f in self._task_index.items() if k[0] == project_id and not f.done()}
            active_members = set(self._members.get(project_id, {}).keys())
        max_running = min(2, self.state.config.runtime.max_members_per_report)
        available_slots = max_running - len(project_tasks)
        if available_slots <= 0:
            return started
        with self.state.db.connect() as conn:
            detail = graph_store.project_detail(conn, project_id)
        if detail is None or detail.project.status in {
            "solved", "completed", "stopped", "timeout", "failed",
            "infra_error", "parked",
        }:
            return started
        running = {intent_id for (pid, intent_id), fut in project_tasks.items() if pid == project_id and not fut.done()}
        open_intents = [i for i in detail.intents if i.to is None]
        category = detail.project.category
        all_claimable = [i for i in open_intents if i.id not in running]
        claimable = [
            intent for intent in all_claimable
            if not self._member_retry_blocked(project_id, intent.id)
        ]
        if not claimable and all_claimable:
            return started
        claimed = [
            i for i in claimable
            if i.worker is not None and i.worker not in active_members
        ]
        unclaimed = [i for i in claimable if i.worker is None]
        if not claimed and not unclaimed:
            reason_trigger = self._reason_trigger(detail)
            if reason_trigger is None:
                return started
            reason_snapshot = detail
            created = self.diamond.plan_next_intent(project_id, reason_snapshot, reason_trigger)
            self._record_reason_checkpoint(project_id, reason_snapshot)
            if created is not None:
                self.state.logger.project(
                    "diamond_reason_planned",
                    project_id,
                    trigger=reason_trigger,
                    intent=created.id,
                )
                return self._dispatch_project(project_id)
            return started
        ordered = (
            sorted(claimed, key=lambda i: (i.created_at, i.id))
            + sorted(unclaimed, key=lambda i: (i.created_at, i.id), reverse=True)
        )
        for intent in ordered:
            if available_slots <= 0:
                break
            # A park can land between the detail snapshot and this launch. The
            # status write is synchronous, so re-reading it here is what stops
            # a parked project from getting one more turn. "created"/"stopped"
            # are still dispatchable because the pentest board spawns seats
            # before transitioning the project explicitly.
            if self.lifecycle.status(project_id) in {"parked", "solved", "completed", "stopped", "timeout", "failed", "infra_error"}:
                return started
            if intent.id in running:
                continue
            if intent.worker is not None and intent.worker in active_members:
                continue
            member_name = self._select_member_for_intent(project_id, detail, intent, active_members)
            if member_name is None:
                continue
            launched = self._launch_member(
                project_id,
                member_name,
                intent.id,
                category,
                intent.description.startswith("bootstrap"),
            )
            if launched is False:
                continue
            if self.lifecycle.status(project_id) in {"parked", "solved", "completed", "stopped", "timeout", "failed", "infra_error"}:
                self.stop_project(project_id)
                return started
            running.add(intent.id)
            active_members.add(member_name)
            available_slots -= 1
            started += 1
        return started

    def _member_retry_blocked(self, project_id: str, intent_id: str) -> bool:
        with self._lock:
            retry_at = self._member_retry_not_before.get((project_id, intent_id))
        return retry_at is not None and monotonic() < retry_at

    def _schedule_member_retry(
        self,
        project_id: str,
        intent_id: str,
        *,
        error: str,
    ) -> None:
        if self.lifecycle.status(project_id) != "running":
            return
        key = (project_id, intent_id)
        with self._lock:
            count = self._member_failure_counts.get(key, 0) + 1
            self._member_failure_counts[key] = count
            delay = self._MEMBER_RETRY_DELAYS[min(count - 1, len(self._MEMBER_RETRY_DELAYS) - 1)]
            self._member_retry_not_before[key] = monotonic() + delay
        safe_error = error[:1000]
        self.state.logger.project(
            "member_task_retry_scheduled",
            project_id,
            intent=intent_id,
            attempt=count,
            delay_seconds=delay,
            error=safe_error,
        )
        self._set_runtime_phase(
            project_id,
            "degraded",
            error=(
                f"Member action failed for {intent_id}; retry {count} in {delay}s. "
                f"{safe_error}"
            )[:1500],
        )

    def _record_member_stall(self, project_id: str, intent_id: str) -> tuple[int, bool]:
        """Defer a repeatedly stalled intent so a concrete alternate branch can run."""
        key = (project_id, intent_id)
        with self._lock:
            count = self._member_stall_counts.get(key, 0) + 1
            self._member_stall_counts[key] = count
            should_defer = count >= self._MAX_CONSECUTIVE_STALLS
            if should_defer:
                self._member_retry_not_before[key] = monotonic() + self._STALL_DEFER_SECONDS
        if should_defer:
            self.state.logger.project(
                "member_intent_deferred",
                project_id,
                intent=intent_id,
                stalls=count,
                delay_seconds=self._STALL_DEFER_SECONDS,
                reason="repeated_stalls",
            )
        return count, should_defer

    def _clear_member_stalls(self, project_id: str, intent_id: str) -> None:
        with self._lock:
            self._member_stall_counts.pop((project_id, intent_id), None)

    def _clear_member_retry(self, project_id: str, intent_id: str) -> None:
        key = (project_id, intent_id)
        with self._lock:
            existed = key in self._member_failure_counts or key in self._member_retry_not_before
            self._member_failure_counts.pop(key, None)
            self._member_retry_not_before.pop(key, None)
            project_has_failures = any(pid == project_id for pid, _ in self._member_failure_counts)
        if existed and not project_has_failures and self.lifecycle.status(project_id) == "running":
            self._set_runtime_phase(project_id, "ready")

    def _clear_project_member_retries(self, project_id: str) -> None:
        with self._lock:
            for key in [key for key in self._member_failure_counts if key[0] == project_id]:
                self._member_failure_counts.pop(key, None)
            for key in [key for key in self._member_retry_not_before if key[0] == project_id]:
                self._member_retry_not_before.pop(key, None)
            for key in [key for key in self._member_stall_counts if key[0] == project_id]:
                self._member_stall_counts.pop(key, None)

    def _reconcile_resources(self) -> None:
        with self.state.db.connect() as conn:
            summaries = graph_store.project_summaries(conn)
        active_project_ids = {
            summary.id
            for summary in summaries
            if summary.status in ("running", "flag_found")
        }
        reclaimed = self.resources.reclaim_orphaned_projects(active_project_ids)
        for project_id in self.state.limiter.active_tasks():
            if project_id not in active_project_ids:
                self.state.limiter.release(project_id)
        if reclaimed:
            self.state.logger.project(
                "orphaned_project_resources_reclaimed",
                "system",
                projects=reclaimed,
            )

    def _queue_project(self, project_id: str) -> None:
        with self._lock:
            if project_id in self._pending_project_ids:
                return
            self._pending_project_ids.add(project_id)
            self._pending_projects.append(project_id)

    def _remove_queued_project(self, project_id: str) -> None:
        with self._lock:
            if project_id not in self._pending_project_ids:
                return
            self._pending_project_ids.discard(project_id)
            self._pending_projects = deque(
                queued for queued in self._pending_projects if queued != project_id
            )

    def _drain_pending_projects(self) -> None:
        while True:
            with self._lock:
                if not self._pending_projects:
                    return
                project_id = self._pending_projects[0]
            if not self._competition_project(project_id) and not self.resources.can_admit_task(project_id):
                return
            self._remove_queued_project(project_id)
            status = self.lifecycle.status(project_id)
            if status == "created" or status == "stopped":
                self.start_project_async(project_id)
            elif status == "running" and (
                not self._startup_in_progress(project_id)
                and self._ensure_project_lease(project_id)
            ):
                self._schedule_running_recovery(project_id)

    def _select_member_for_intent(self, project_id: str, detail, intent, active: set[str]) -> str | None:
        preferred = self._intent_member_candidates(detail, intent)
        allowed = None
        if self._competition_project(project_id):
            allowed = self._competition_members(project_id)
            if allowed is not None:
                preferred = [name for name in preferred if name in allowed]
        return self._pick_idle_member(
            project_id, detail=detail, active=active, preferred=preferred, allowed=allowed,
        )

    def _intent_member_candidates(self, detail, intent) -> list[str]:
        roles = {agent.name: agent.role for agent in detail.agents}
        candidates: list[str] = []

        def add(name: str | None) -> None:
            if name and roles.get(name) == "member" and name not in candidates:
                candidates.append(name)

        add(intent.worker)
        add(intent.creator)
        intent_ref = f"intent:{intent.id}"
        for link in detail.agent_links:
            if link.kind == "explore" and link.dst == intent_ref:
                add(link.src)
        return candidates

    def _pick_idle_member(
        self,
        project_id: str,
        detail=None,
        active: set[str] | None = None,
        preferred: list[str] | None = None,
        allowed: set[str] | None = None,
    ) -> str | None:
        if active is None:
            with self._lock:
                active = set(self._members.get(project_id, {}).keys())
        with self._lock:
            globally_occupied = self._global_active_members_locked() | self._reserved_members
        idle = [
            member.name for member in self.state.config.available_members()
            if member.name not in active and member.name not in globally_occupied
        ]
        if is_curator_project(self.state.db, project_id):
            idle = [name for name in idle if name != SUGILITE]
        if allowed is not None:
            idle = [name for name in idle if name in allowed]
        if not idle:
            return None
        preferred = preferred or []
        for name in preferred:
            if name in idle:
                return name
        if detail is None:
            with self.state.db.connect() as conn:
                detail = graph_store.project_detail(conn, project_id)
        if detail is None:
            return idle[0]
        project_members = {agent.name for agent in detail.agents if agent.role == "member"}
        candidates = [name for name in idle if name in project_members] or idle
        configured = {member.name for member in self.state.config.available_members()}
        allocation_order = [
            name for name in ("aventurine", "pearl") if name in configured
        ]
        allocation_order.extend(
            member.name for member in self.state.config.available_members()
            if member.name not in allocation_order
        )
        config_order = {name: idx for idx, name in enumerate(allocation_order)}
        return min(candidates, key=lambda name: self._member_dispatch_score(detail, name, config_order.get(name, 10_000)))

    def _member_dispatch_score(self, detail, name: str, config_index: int) -> tuple[int, int, int]:
        load = 0
        last_link_id = 0
        for intent in detail.intents:
            if intent.worker == name:
                load += 2
            if intent.creator == name:
                load += 1
        for link in detail.agent_links:
            if link.kind == "explore" and link.src == name:
                load += 1
                last_link_id = max(last_link_id, link.id)
            elif link.kind == "assign" and link.dst == name:
                last_link_id = max(last_link_id, link.id)
        return (load, last_link_id, config_index)

    def _project_running_future_count(self, project_id: str) -> int:
        with self._lock:
            return sum(
                1
                for (pid, _), future in self._task_index.items()
                if pid == project_id and not future.done()
            )

    def _project_open_intent_count(self, detail) -> int:
        return sum(1 for intent in detail.intents if intent.to is None)

    def _initialize_reason_checkpoints(self, summaries) -> None:
        running_ids = {summary.id for summary in summaries if summary.status == "running"}
        for project_id in list(self._reason_checkpoints):
            if project_id not in running_ids:
                self._reason_checkpoints.pop(project_id, None)
        for summary in summaries:
            if summary.status != "running" or summary.id in self._reason_checkpoints:
                continue
            open_intent_count = summary.working_intent_count + summary.unclaimed_intent_count
            if open_intent_count == 0:
                continue
            self._reason_checkpoints[summary.id] = ReasonCheckpoint(
                fact_count=summary.fact_count,
                hint_count=summary.hint_count,
                open_intent_count=open_intent_count,
            )
            self.state.logger.project(
                "diamond_reason_checkpoint_initialized",
                summary.id,
                facts=summary.fact_count,
                hints=summary.hint_count,
                open_intents=open_intent_count,
            )

    def _reason_trigger(self, detail) -> str | None:
        if detail.project.category == "pentest":
            return "pentest_graph_changed"
        open_intent_count = self._project_open_intent_count(detail)
        checkpoint = self._reason_checkpoints.get(detail.project.id)
        if checkpoint is None:
            return "initial"
        changes: list[str] = []
        if len(detail.facts) > checkpoint.fact_count:
            changes.append(f"facts:{checkpoint.fact_count}->{len(detail.facts)}")
        if len(detail.hints) > checkpoint.hint_count:
            changes.append(f"hints:{checkpoint.hint_count}->{len(detail.hints)}")
        if checkpoint.open_intent_count > 0 and open_intent_count == 0:
            changes.append(f"open_intents:{checkpoint.open_intent_count}->0")
        if not changes:
            return None
        return ",".join(changes)

    def _record_reason_checkpoint(self, project_id: str, detail) -> None:
        """Record the pre-reason graph snapshot, matching Cairn's checkpoint gate.

        A reason pass may create a new intent. That intent is work to dispatch, not
        a graph-state change that should immediately trigger another reason pass.
        """
        checkpoint = ReasonCheckpoint(
            fact_count=len(detail.facts),
            hint_count=len(detail.hints),
            open_intent_count=self._project_open_intent_count(detail),
        )
        self._reason_checkpoints[project_id] = checkpoint
        self.state.logger.project(
            "diamond_reason_checkpoint_updated",
            project_id,
            facts=checkpoint.fact_count,
            hints=checkpoint.hint_count,
            open_intents=checkpoint.open_intent_count,
        )

    def _reap_finished_futures(self) -> None:
        done: list[tuple[str, str, Any]] = []
        with self._lock:
            for (project_id, intent_id), future in list(self._task_index.items()):
                if future.done():
                    done.append((project_id, intent_id, future))
        for project_id, intent_id, future in done:
            crashed = False
            failure_error = "member task returned no result"
            lease = None
            try:
                result = future.result()
            except Exception as exc:
                _recovery_logger.debug('Error handled in _reap_finished_futures', exc_info=True)
                crashed = True
                failure_error = f"{type(exc).__name__}: {exc}"
                self.state.logger.project(
                    "member_task_crash",
                    project_id,
                    intent=intent_id,
                    error=failure_error,
                )
                result = None
            finally:
                with self._lock:
                    if self._task_index.get((project_id, intent_id)) is future:
                        self._task_index.pop((project_id, intent_id), None)
                    lease = self._intent_leases.get((project_id, intent_id))
                if lease is not None:
                    self._release_member_assignment(
                        project_id,
                        intent_id,
                        lease.owner,
                        lease.token,
                    )
            if result is None:
                if not crashed:
                    self.state.logger.project("member_task_failed", project_id, intent=intent_id)
                self._schedule_member_retry(
                    project_id,
                    intent_id,
                    error=failure_error,
                )
                continue
            if result.status == "failed":
                self.state.logger.project(
                    "member_task_failed",
                    project_id,
                    intent=intent_id,
                    steps=result.steps,
                    error=result.error,
                    retryable=result.retryable is not False,
                    error_kind=result.error_kind,
                )
                if result.retryable is False:
                    self._clear_member_retry(project_id, intent_id)
                else:
                    self._schedule_member_retry(
                        project_id,
                        intent_id,
                        error=result.error or "member action failed",
                    )
                continue
            self._clear_member_retry(project_id, intent_id)
            if result.status == "rotate":
                member = getattr(lease, "worker", None)
                if self._rotate_competition_seat(project_id, intent_id, result, member):
                    self._clear_member_stalls(project_id, intent_id)
                else:
                    stalls, deferred = self._record_member_stall(project_id, intent_id)
                    self._schedule_member_retry(
                        project_id,
                        intent_id,
                        error=result.error or "compaction made no progress",
                    )
                    self.state.logger.project(
                        "member_rotation_fallback",
                        project_id,
                        intent=intent_id,
                        steps=result.steps,
                        error_kind=result.error_kind,
                        consecutive_stalls=stalls,
                    )
                continue
            if result.status == "stalled":
                stalls, deferred = self._record_member_stall(project_id, intent_id)
                self.state.logger.project(
                    "member_task_stalled",
                    project_id,
                    intent=intent_id,
                    steps=result.steps,
                    retryable=result.retryable,
                    error_kind=result.error_kind,
                    error=result.error,
                    consecutive_stalls=stalls,
                    deferred=deferred,
                )
            elif result.status == "done":
                self._clear_member_stalls(project_id, intent_id)
                self.state.logger.project("member_task_done", project_id, intent=intent_id, steps=result.steps)
            elif result.status == "concluded":
                self._clear_member_stalls(project_id, intent_id)
                self.state.logger.project("member_task_concluded", project_id, intent=intent_id, fact=result.fact_id)
                if result.fact_id is not None:
                    self._broadcast_fact(project_id, result.fact_id, self._intent_worker(project_id, intent_id))
                    self._flag_followup_from_fact(project_id, result.fact_id)
            elif result.status == "flag":
                self._clear_member_stalls(project_id, intent_id)
                self.state.logger.project("member_task_flag", project_id, intent=intent_id, flag=result.flag)

    def _rotate_competition_seat(
        self, project_id: str, intent_id: str, result, member: str | None = None,
    ) -> bool:
        """Hand a no-progress seat to another Member instead of re-running it.

        The compaction limit used to raise SessionNeedsRebuild, which the
        scheduler turned into a plain retry of the same intent/session. This
        path asks CompetitionService to move the seat (handoff, or a rebuild
        under a new epoch), so the next attempt gets a different worker on the
        same durable transcript instead of the same Member walking the same
        dead end.
        """
        competition = getattr(self.state, "competition", None)
        rotate = getattr(competition, "rotate_stalled_seat", None) if competition else None
        if not callable(rotate):
            return False
        try:
            with self.state.db.connect() as connection:
                row = connection.execute(
                    """SELECT a.id AS assignment_id, a.run_id, a.challenge_id, a.member
                       FROM competition_assignments a
                       JOIN competition_challenges c ON c.id = a.challenge_id
                       WHERE c.project_id = %s AND a.released_at IS NULL
                         AND (%s::text IS NULL OR a.member = %s)
                       ORDER BY a.position, a.id
                       LIMIT 1""",
                    (project_id, member, member),
                ).fetchone()
        except Exception:
            _recovery_logger.debug("rotation lookup failed", exc_info=True)
            return False
        if row is None:
            return False
        self.state.logger.project(
            "member_rotation_requested",
            project_id,
            intent=intent_id,
            assignment=row["assignment_id"],
            member=row["member"],
            error_kind=getattr(result, "error_kind", ""),
        )
        try:
            rotated = bool(
                rotate(
                    row["run_id"],
                    row["challenge_id"],
                    row["assignment_id"],
                    reason=getattr(result, "error_kind", "") or "no_progress",
                )
            )
        except Exception as exc:
            _recovery_logger.debug("rotation failed", exc_info=True)
            self.state.logger.project(
                "member_rotation_failed",
                project_id,
                intent=intent_id,
                error=f"{type(exc).__name__}: {exc}",
            )
            return False
        return rotated

    def _flag_followup_from_fact(self, project_id: str, fact_id: str) -> None:
        """Turn a flag-shaped conclusion into an explicit submit tool task.

        A prose ``conclude`` is evidence only.  The follow-up intent keeps the
        submission contract enforceable while avoiding an automatic network
        submission when a conclusion contains multiple candidates.
        """
        with self.state.db.connect() as connection:
            connection.execute(
                "SELECT id FROM projects WHERE id=%s FOR UPDATE", (project_id,)
            )
            row = connection.execute(
                "SELECT description FROM facts WHERE project_id=%s AND id=%s",
                (project_id, fact_id),
            ).fetchone()
            if row is None:
                return
            text = row["description"]
            if re.search(r"\b(?:example|placeholder|sample flag)\b|示例|占位", text, re.IGNORECASE):
                return
            candidates = sorted(set(re.findall(r"(?:[A-Za-z0-9_]*ctf|flag)\{[^}\n]{1,400}\}", text, re.IGNORECASE)))
            if len(candidates) != 1:
                if len(candidates) > 1:
                    self.state.logger.project(
                        "flag.multiple_candidates_in_fact", project_id, fact_id=fact_id,
                        candidates=len(candidates),
                    )
                return
            candidate = candidates[0]
            existing = connection.execute(
                "SELECT 1 FROM flag_submissions WHERE project_id=%s AND normalized_flag=%s LIMIT 1",
                (project_id, candidate),
            ).fetchone()
            if existing:
                return
            description = "Submit the verified flag with the submit_flag tool; do not conclude prose"
            open_intent = edge_store.find_similar_open_intent(
                connection, project_id, [fact_id], description,
            )
            if open_intent is None:
                edge_store.create_intent(
                    connection, project_id, [fact_id],
                    description,
                    "orchestrator",
                )
            self.state.logger.project(
                "flag.found_in_fact_without_submission", project_id,
                fact_id=fact_id, candidate=candidate,
            )
            competition = connection.execute(
                """SELECT c.run_id,c.id AS challenge_id FROM competition_challenges c
                   WHERE c.project_id=%s ORDER BY c.id LIMIT 1""",
                (project_id,),
            ).fetchone()
            if competition:
                connection.execute(
                    """INSERT INTO competition_run_events (run_id,kind,payload)
                       VALUES (%s,'flag.found_in_fact_without_submission',%s)""",
                    (competition["run_id"], Jsonb({
                        "challenge_id": competition["challenge_id"],
                        "fact_id": fact_id,
                        "candidate": candidate,
                    })),
                )

    def _intent_worker(self, project_id: str, intent_id: str) -> str | None:
        with self.state.db.connect() as conn:
            row = edge_store.get_intent(conn, project_id, intent_id)
            return row["worker"] if row is not None else None

    def wait(self, project_id: str, timeout: float = 30.0) -> None:
        from time import monotonic, sleep

        deadline = monotonic() + timeout
        while monotonic() < deadline:
            with self._lock:
                futures = list(self._futures.get(project_id, []))
                startup = self._startup_futures.get(project_id)
            if startup is not None:
                futures.append(startup)
            pending = [f for f in futures if not f.done()]
            status = self.lifecycle.status(project_id)
            if (
                not pending
                and status in ("solved", "stopped", "failed", "infra_error", "flag_found")
                and (status == "solved" or self._completing == set())
            ):
                return
            sleep(0.05)

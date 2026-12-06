from __future__ import annotations

from concurrent.futures import (
    CancelledError as FuturesCancelledError,
    TimeoutError as FuturesTimeoutError,
)
from contextlib import suppress
from datetime import datetime, timezone
from time import monotonic
from typing import Any

from backend.core.orchestration.support import (
    _recovery_logger,
)


class ProjectParkingMixin:
    """Epoch-fenced parking, convergence checks and idle resource reclamation.

    Uses the facade-owned state and locks; do not instantiate separately.
    """

    # ------------------------------------------------------------------
    # Park lifecycle (plan IV)
    # ------------------------------------------------------------------

    def _cancel_startup_future(self, project_id: str) -> None:
        """Detach a not-yet-finished startup so it cannot fight the park."""

        with self._lock:
            future = self._startup_futures.pop(project_id, None)
            self._startup_project_ids.discard(project_id)
        if future is not None:
            future.cancel()

    def _competition_run_store(self):
        """Return a run-event store even when no coordinator object exists.

        Park diagnostics are durable competition evidence, so they must not
        depend on ``state.competition`` being wired: a shutdown or a focused
        orchestrator test still owns a database and should still record why a
        project was parked or reaped.
        """

        competition = getattr(self.state, "competition", None)
        store = getattr(competition, "store", None)
        if store is not None:
            return store
        try:
            from backend.competition.store import CompetitionStore

            return CompetitionStore(self.state.db)
        except Exception:
            _recovery_logger.debug("competition store unavailable", exc_info=True)
            return None

    def _stop_members_for_park(
        self, project_id: str, *, timeout: float = 30.0,
    ) -> dict[str, Any]:
        """Stop this project's Members and join their turns with a hard cap.

        ``member.stop()`` only flips the cancel event; a Member inside a
        provider call can keep the thread alive. The join therefore has a
        timeout and a timeout is reported as ``member_join_timeout`` instead of
        blocking the scheduler forever.
        """

        with self._lock:
            members = dict(self._members.get(project_id, {}))
            futures = list(self._futures.get(project_id, []))
        for member in members.values():
            with suppress(Exception):
                member.stop()
        deadline = monotonic() + max(0.0, timeout)
        for future in futures:
            remaining = deadline - monotonic()
            if remaining <= 0:
                break
            try:
                future.result(timeout=remaining)
            except FuturesTimeoutError:
                break
            except (Exception, FuturesCancelledError):
                continue
        with self._lock:
            still_running = sorted(
                name for name, member in self._members.get(project_id, {}).items()
                if not member._stop.is_set()
            )
        if still_running:
            self.state.logger.project(
                "member_join_timeout",
                project_id,
                members=still_running,
                timeout_seconds=timeout,
            )
        return {"members_joined": sorted(members), "join_timeout": still_running}

    def _park_convergence(self, project_id: str) -> dict[str, Any]:
        """Read the three signals a converged park must have released.

        A park is only settled when no Member can turn, no scheduler lease is
        live, no container is still owned by the project, and no assignment
        can hand it a seat again. The diagnostics are recorded even on success
        so the 30-second check is auditable.
        """

        with self._lock:
            members = {
                name: not member._stop.is_set()
                for name, member in self._members.get(project_id, {}).items()
            }
            startup = project_id in self._startup_project_ids
            pending_tasks = sorted(
                intent_id for (pid, intent_id), future in self._task_index.items()
                if pid == project_id and not future.done()
            )
        containers: list[str] = []
        with suppress(Exception):
            containers = sorted(
                key[1] for key in self.state.pool.active_keys()
                if key[0] == project_id
            )
        engine_live = False
        with suppress(Exception), self.state.db.connect() as connection:
            row = connection.execute(
                """SELECT engine_owner, engine_lease_expires_at FROM projects
                   WHERE id=%s""",
                (project_id,),
            ).fetchone()
            if row is not None and row["engine_owner"]:
                expires = row["engine_lease_expires_at"]
                engine_live = expires is not None and expires > datetime.now(timezone.utc)
        challenge_id = None
        active_assignments = 0
        with suppress(Exception), self.state.db.connect() as connection:
            row = connection.execute(
                """SELECT c.id AS challenge_id,
                          (SELECT count(*) FROM competition_assignments a
                            WHERE a.challenge_id=c.id AND a.released_at IS NULL
                          ) AS active_assignments
                   FROM competition_challenges c
                   WHERE c.project_id=%s LIMIT 1""",
                (project_id,),
            ).fetchone()
            if row is not None:
                challenge_id = row["challenge_id"]
                active_assignments = int(row["active_assignments"] or 0)
        active_members = sorted(name for name, live in members.items() if live)
        payload: dict[str, Any] = {
            "project_id": project_id,
            "challenge_id": challenge_id,
            "settled": (
                not active_members
                and not engine_live
                and not containers
                and not startup
                and not pending_tasks
                and active_assignments == 0
            ),
            "active_members": active_members,
            "engine_lease": engine_live,
            "running_containers": containers,
            "startup_in_progress": startup,
            "pending_tasks": pending_tasks,
            "active_assignments": active_assignments,
        }
        return payload

    def _repair_park_convergence(self, project_id: str) -> None:
        """Second pass over everything a park should already have released."""

        with self._lock:
            members = list(self._members.get(project_id, {}).values())
        for member in members:
            with suppress(Exception):
                member.stop()
        self._release_owned_intent_leases(project_id)
        self._release_project_lease(project_id)
        with suppress(Exception):
            self.resources.release_project(project_id)
        with suppress(Exception):
            self.projects.teardown(project_id)
        with suppress(Exception):
            self.state.pool.stop_project(project_id)
        with suppress(Exception), self.state.db.connect() as connection:
            connection.execute(
                "UPDATE agents SET state = 'idle' WHERE project_id = %s AND role = 'member'",
                (project_id,),
            )
        with suppress(Exception), self.state.db.connect() as connection:
            row = connection.execute(
                """SELECT rc.run_id, c.id AS challenge_id FROM competition_challenges c
                   JOIN competition_run_challenges rc ON rc.challenge_id=c.id
                   WHERE c.project_id=%s LIMIT 1""",
                (project_id,),
            ).fetchone()
        if row is not None:
            store = self._competition_run_store()
            if store is not None:
                with suppress(Exception):
                    store.release_challenge_assignments(
                        row["run_id"], row["challenge_id"]
                    )

    def _record_park_settled(self, project_id: str, payload: dict[str, Any]) -> None:
        """Record the 30-second convergence check (success and failure)."""

        attempt = int(payload.get("attempts") or 1)
        fields = {
            "settled": bool(payload.get("settled")),
            "attempts": attempt,
            "active_members": payload.get("active_members") or [],
            "engine_lease": bool(payload.get("engine_lease")),
            "running_containers": payload.get("running_containers") or [],
            "active_assignments": int(payload.get("active_assignments") or 0),
        }
        self.state.logger.project("project_park_settled", project_id, **fields)
        challenge_id = payload.get("challenge_id")
        if not challenge_id:
            return
        store = self._competition_run_store()
        if store is None:
            return
        with suppress(Exception), self.state.db.connect() as connection:
            row = connection.execute(
                """SELECT rc.run_id FROM competition_run_challenges rc
                   WHERE rc.challenge_id=%s ORDER BY rc.run_id LIMIT 1""",
                (challenge_id,),
            ).fetchone()
        if row is None:
            return
        run_id = row["run_id"]
        try:
            if store.get_run(run_id)["status"] in {"finished", "stopped"}:
                return
        except Exception:
            return
        with suppress(Exception):
            store.append_run_event(
                run_id, "challenge.park_settled",
                {
                    "project_id": project_id,
                    "challenge_id": challenge_id,
                    "settled": fields["settled"],
                    "attempts": attempt,
                    "active_members": fields["active_members"],
                    "engine_lease": fields["engine_lease"],
                    "running_containers": fields["running_containers"],
                    "active_assignments": fields["active_assignments"],
                },
            )

    def _schedule_park_settle(
        self, project_id: str, *, attempt: int = 0, reason: str = "",
    ) -> None:
        runtime = getattr(self.state.config, "runtime", None)
        try:
            delay = max(5.0, float(getattr(runtime, "park_settle_seconds", 30) or 30))
        except (TypeError, ValueError):
            delay = 30.0
        with self._lock:
            self._park_settle_checks[project_id] = {
                "due": monotonic() + delay,
                "attempt": attempt,
                "reason": reason,
            }

    def _process_park_settle_checks(self) -> None:
        """Tick-driven convergence check; retries the repair exactly once."""

        now = monotonic()
        with self._lock:
            due = [
                project_id for project_id, item
                in self._park_settle_checks.items() if item["due"] <= now
            ]
        for project_id in due:
            with self._lock:
                item = self._park_settle_checks.pop(project_id, None)
            if item is None:
                continue
            if self.lifecycle.status(project_id) != "parked":
                # Re-dispatched or closed meanwhile: the check no longer applies.
                continue
            result = self._park_convergence(project_id)
            attempt = int(item.get("attempt") or 0)
            result["attempts"] = attempt + 1
            if not result["settled"] and attempt < 1:
                self._repair_park_convergence(project_id)
                self._schedule_park_settle(
                    project_id, attempt=attempt + 1,
                    reason=str(item.get("reason") or ""),
                )
                continue
            self._record_park_settled(project_id, result)

    def park_project(self, project_id: str, reason: str = "parked") -> dict[str, Any]:
        """Move a project to the parked terminal state, keeping its workspace.

        Ordering matters and is the whole point of the plan: the cooldown and
        the status are written before resources move, so no tick can see a
        challenge that has neither a seat nor a parked flag and dispatch it
        again. A park epoch invalidates any startup future that was already in
        flight; the scheduler's next explicit dispatch captures the new epoch.
        """

        with self._lock:
            self._park_epochs[project_id] = int(self._park_epochs.get(project_id, 0)) + 1
        previous = self.lifecycle.status(project_id)
        # 1) Cooldown state first, before any resource is touched.
        self._set_project_status(project_id, "parked")
        # 2) Cancel an in-flight startup, then stop and join the Members.
        self._cancel_startup_future(project_id)
        self._remove_queued_project(project_id)
        self._clear_project_member_retries(project_id)
        self._dispose_curator(project_id)
        runtime = getattr(self.state.config, "runtime", None)
        try:
            join_timeout = float(getattr(runtime, "park_join_timeout_seconds", 30) or 30)
        except (TypeError, ValueError):
            join_timeout = 30.0
        stopped = self._stop_members_for_park(project_id, timeout=join_timeout)
        # 3) Release every lease and every owned resource.
        self._release_owned_intent_leases(project_id)
        self._release_project_lease(project_id)
        with suppress(Exception):
            self.resources.release_project(project_id)
        with suppress(Exception):
            self.projects.teardown(project_id)
        with suppress(Exception):
            self.state.pool.stop_project(project_id)
        with suppress(Exception), self.state.db.connect() as connection:
            connection.execute(
                "UPDATE agents SET state = 'idle' WHERE project_id = %s AND role = 'member'",
                (project_id,),
            )
        # 4) Publish the phase and schedule the convergence check.
        self._set_runtime_phase(project_id, "parked", error=str(reason or "parked")[:200])
        self.state.logger.project(
            "project_parked",
            project_id,
            reason=str(reason)[:200],
            previous_status=previous,
            members=stopped["members_joined"],
            join_timeout=stopped["join_timeout"],
        )
        self._schedule_park_settle(project_id, attempt=0, reason=reason)
        return {
            "project_id": project_id,
            "status": "parked",
            "previous_status": previous,
            "members_joined": stopped["members_joined"],
            "join_timeout": stopped["join_timeout"],
        }

    def _reap_idle_projects(self, summaries) -> None:
        """Reclaim a running project whose seats and turns are gone (plan IV).

        A project that is still ``running`` after its Members disappeared holds
        a platform slot until the run ends. This scan is its owner: no active
        assignment, no live Member and no new turn for ``reap_idle_minutes``
        parks the project.
        """

        runtime = getattr(self.state.config, "runtime", None)
        try:
            idle_minutes = max(5, int(getattr(runtime, "reap_idle_minutes", 15) or 15))
        except (TypeError, ValueError):
            idle_minutes = 15
        threshold = float(idle_minutes) * 60.0
        running = [
            summary for summary in summaries
            if summary.status == "running" and not self._is_parked(summary)
        ]
        if not running:
            return
        project_ids = [summary.id for summary in running]
        rows = []
        with suppress(Exception), self.state.db.connect() as connection:
            rows = connection.execute(
                """SELECT c.project_id, c.id AS challenge_id, rc.run_id,
                          GREATEST(
                            COALESCE((SELECT max(t.started_at) FROM agent_turns t
                                       JOIN competition_sessions s ON s.id=t.session_id
                                      WHERE s.challenge_id=c.id), to_timestamp(0)),
                            COALESCE((SELECT max(f.created_at) FROM facts f
                                      WHERE f.project_id=c.project_id), to_timestamp(0)),
                            COALESCE((SELECT max(j.last_progress_at) FROM agent_jobs j
                                      WHERE j.project_id=c.project_id), to_timestamp(0))
                          )::timestamptz AS last_activity,
                          (SELECT count(*) FROM competition_assignments a
                            WHERE a.challenge_id=c.id AND a.released_at IS NULL
                          ) AS active_assignments
                   FROM competition_challenges c
                   JOIN competition_run_challenges rc ON rc.challenge_id=c.id
                   JOIN competition_runs r ON r.id=rc.run_id
                  WHERE c.project_id = ANY(%s)
                    AND c.state IN ('ready','assigned','solving')
                    AND r.status IN ('running','paused')""",
                (project_ids,),
            ).fetchall()
        by_project = {row["project_id"]: row for row in rows}
        now = datetime.now(timezone.utc)
        for project_id in project_ids:
            row = by_project.get(project_id)
            if row is None:
                continue
            if int(row["active_assignments"] or 0) > 0:
                continue
            with self._lock:
                live_members = list(self._members.get(project_id, {}))
                pending_tasks = [
                    intent_id for (pid, intent_id), future in self._task_index.items()
                    if pid == project_id and not future.done()
                ]
            if live_members or pending_tasks:
                continue
            if self._startup_in_progress(project_id):
                continue
            last_activity = row["last_activity"] or now
            if isinstance(last_activity, str):
                last_activity = datetime.fromisoformat(
                    last_activity.replace("Z", "+00:00")
                )
            idle_seconds = (now - last_activity).total_seconds()
            if idle_seconds < threshold:
                continue
            if not self._ensure_project_lease(project_id):
                continue
            observed_minutes = round(idle_seconds / 60.0, 2)
            self.park_project(project_id, "reaped-idle")
            self.state.logger.project(
                "project_reaped",
                project_id,
                reason="idle",
                idle_minutes=observed_minutes,
                challenge_id=row["challenge_id"],
                run_id=row["run_id"],
                active_assignments=0,
            )
            store = self._competition_run_store()
            if store is not None:
                with suppress(Exception):
                    store.append_run_event(
                        row["run_id"], "project.reaped",
                        {
                            "project_id": project_id,
                            "challenge_id": row["challenge_id"],
                            "idle_minutes": observed_minutes,
                            "reason": "idle",
                        },
                    )

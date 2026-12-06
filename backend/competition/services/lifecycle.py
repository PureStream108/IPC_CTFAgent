from __future__ import annotations

import json
import time
from contextlib import suppress
from datetime import datetime, timedelta, timezone

from psycopg.types.json import Jsonb

from backend.competition.services.support import (
    _recovery_logger,
    _timestamp,
)
from backend.competition.store import CompetitionConflict


class RunLifecycleMixin:
    """Run deadlines, terminal transitions and resource convergence.

    Uses the facade-owned state and locks; do not instantiate separately.
    """

    @staticmethod
    def _is_platform_closed(exc: BaseException) -> bool:
        return str(getattr(exc, "reason", "") or "") in {"ended", "closed"}

    def _note_platform_closed(self, run_id: str, exc: BaseException) -> None:
        """Remember that the platform task is gone; tick() performs the teardown."""

        message = f"{type(exc).__name__}: {exc}"[:400]
        self._closed_runs.setdefault(str(run_id), message)

    def _flush_platform_closed(self) -> None:
        """Finish every run whose platform task has ended."""

        if not self._closed_runs:
            return
        pending = dict(self._closed_runs)
        self._closed_runs.clear()
        for run_id, message in pending.items():
            try:
                run = self.store.get_run(run_id)
            except KeyError:
                continue
            if run["status"] in {"finished", "stopped"}:
                continue
            try:
                self._close_run(run, reason="platform_closed", error=message)
            except Exception as exc:
                _recovery_logger.debug("Error handled in _flush_platform_closed", exc_info=True)
                with suppress(Exception):
                    self.store.append_run_event(
                        run_id, "run.close_failed",
                        {"error": f"{type(exc).__name__}: {exc}"[:400]},
                    )
                self._closed_runs.setdefault(run_id, message)

    def _close_run(self, run: dict, *, reason: str, error: str = "") -> None:
        """Finish a run the platform has already closed.

        The platform is gone, so waiting the full drain budget would only eat
        the deadline: ``_finish_run(platform_closed=True)`` abandons the stops
        immediately instead of retrying calls the platform will never answer.
        """

        run_id = run["id"]
        current = self.store.get_run(run_id)
        if current["status"] in {"finished", "stopped"}:
            return
        self.store.append_run_event(
            run_id, "run.platform_closed", {"reason": reason, "error": error},
        )
        if current["status"] in {"preflight", "importing", "blocked"}:
            current = self.store.transition_run(
                run_id, "stopped", revision=current["revision"], permit_active=True,
            )
            self._teardown_stopped_run(run_id, current)
            self.store.append_run_event(run_id, "run.stopped", {"reason": reason})
            return
        self._finish_run(current, reason=reason, platform_closed=True)

    def _teardown_stopped_run(self, run_id: str, run: dict) -> None:
        """Tear a stopped run down so no step's failure strands a seat (T4).

        The revision transition has already landed, so the run *is* stopped the
        instant this returns regardless of what happens here. The danger the old
        ordering carried was that a raising ``_stop_owned_instances`` skipped the
        ``run.stopped`` event and left assignments live, so the orchestrator's
        recovery loop later resurrected the seat. Every step here is therefore
        best-effort and isolated: a failure in one is recorded and the rest
        still run, and releasing the seats/leases is attempted before the slow,
        failure-prone container teardown so a container error can never leave a
        lease holding a seat the scheduler would reclaim.
        """
        steps = (
            ("stop_projects", lambda: self._stop_run_projects(run_id)),
            ("release_assignments", lambda: self.store.release_run_assignments(run_id)),
            ("stop_instances", lambda: self._stop_owned_instances(run)),
            ("drain_pentest", lambda: self._drain_pentest(run_id)),
        )
        for label, step in steps:
            try:
                self._run_teardown_step(step)
            except Exception as exc:
                _recovery_logger.debug('Error handled in _teardown_stopped_run', exc_info=True)
                self.state.logger.project(
                    "competition_teardown_step_failed", run_id,
                    step=label, error=f"{type(exc).__name__}: {exc}",
                )
                with suppress(Exception):
                    self.store.append_run_event(
                        run_id, "run.teardown_failed",
                        {"step": label, "error": f"{type(exc).__name__}: {exc}"},
                    )

    @staticmethod
    def _run_teardown_step(step, *, attempts: int = 3, base_delay: float = 0.2) -> None:
        """Run one teardown step with a bounded retry on a transient failure.

        Teardown races the very conditions that make it necessary (a dying
        engine, a container mid-removal), so a first attempt can fail on a
        transient error that a short retry clears. The budget is small and
        bounded: a step that still fails after it propagates to the caller,
        which records it and moves on rather than looping forever.
        """
        last: Exception | None = None
        for attempt in range(1, attempts + 1):
            try:
                step()
                return
            except Exception as exc:
                _recovery_logger.debug('Error handled in _run_teardown_step', exc_info=True)
                last = exc
                if attempt >= attempts:
                    break
                time.sleep(base_delay * attempt)
        if last is not None:
            raise last

    def _run_is_terminal(self, run_id: str) -> bool:
        try:
            return self.store.get_run(run_id)["status"] in {"finished", "stopped"}
        except Exception:
            _recovery_logger.debug("terminal run lookup failed", exc_info=True)
            return False

    def _finish_run(
        self, run: dict, *, reason: str, platform_closed: bool = False,
    ) -> dict | None:
        """Drain-then-finish: close the gate, stop instances, then finish.

        Ordering is the contract: nothing may append ``run.finished`` before
        every owned instance has either stopped or been explicitly abandoned.
        The summary event and the summary file therefore land before the
        terminal event, which keeps ``post_finish_events`` at zero.
        """

        run_id = run["id"]
        current = self.store.get_run(run_id)
        if current["status"] in {"finished", "stopped"}:
            return current
        if current["status"] in {"running", "paused"}:
            try:
                current = self.store.transition_run(
                    run_id, "draining", revision=current["revision"], permit_active=True,
                )
            except CompetitionConflict:
                current = self.store.get_run(run_id)
            if current["status"] == "draining":
                self.store.append_run_event(run_id, "run.draining", {"reason": reason})
        if current["status"] != "draining":
            return current
        # 1) Close the gate: no new assignment or instance may start from here.
        with suppress(Exception), self.state.db.connect() as connection:
            connection.execute(
                """UPDATE competition_challenges SET state='expired'
                   WHERE id IN (SELECT challenge_id FROM competition_run_challenges WHERE run_id=%s)
                   AND state NOT IN ('solved','expired','withdrawn','cancelled','exhausted')""",
                (run_id,),
            )
        # 2) Local seats and projects first: this is what stops new turns.
        steps = (
            ("stop_projects", lambda: self._stop_run_projects(run_id)),
            ("release_assignments", lambda: self.store.release_run_assignments(run_id)),
        )
        for label, step in steps:
            try:
                self._run_teardown_step(step)
            except Exception as exc:
                _recovery_logger.debug("Error handled in _finish_run", exc_info=True)
                self.state.logger.project(
                    "competition_teardown_step_failed", run_id,
                    step=label, error=f"{type(exc).__name__}: {exc}",
                )
                with suppress(Exception):
                    self.store.append_run_event(
                        run_id, "run.teardown_failed",
                        {"step": label, "error": f"{type(exc).__name__}: {exc}"},
                    )
        # 3) Drain every remote instance (bounded, concurrent, observable).
        #    A drain failure must never keep the run from reaching a terminal
        #    state: record what is known and finish with an error summary.
        try:
            drain = self._drain_instances(current, abandon=platform_closed)
        except Exception as exc:
            _recovery_logger.debug("Error handled in _finish_run drain", exc_info=True)
            drain = {
                "total": 0,
                "stopped": 0,
                "abandoned": 0,
                "timeout": False,
                "platform_closed": bool(platform_closed),
                "elapsed_ms": 0,
                "error": f"{type(exc).__name__}: {exc}"[:400],
            }
            with suppress(Exception):
                self.state.logger.project(
                    "competition_teardown_step_failed", run_id,
                    step="drain_instances", error=drain["error"],
                )
            with suppress(Exception):
                self.store.append_run_event(run_id, "run.drain_summary", dict(drain))
        # 4) Pentest mode last so its tick stays gated from now on.
        try:
            self._run_teardown_step(lambda: self._drain_pentest(run_id))
        except Exception as exc:
            _recovery_logger.debug("Error handled in _finish_run drain_pentest", exc_info=True)
            self.state.logger.project(
                "competition_teardown_step_failed", run_id,
                step="drain_pentest", error=f"{type(exc).__name__}: {exc}",
            )
        # 5) Only now is the run finished. The summary file is written first so
        #    run.finished is the last event of the run.
        latest = self.store.get_run(run_id)
        if latest["status"] == "draining":
            latest = self.store.transition_run(
                run_id, "finished", revision=latest["revision"], permit_active=True,
            )
        self._write_run_summary(self.store.get_run(run_id))
        self.store.append_run_event(
            run_id, "run.finished", {"reason": reason, "drain": drain},
        )
        return self.store.get_run(run_id)

    def _drain_pentest(self, run_id: str) -> None:
        """Close the pentest mode when the run hosting it ends.

        The CTF teardown already stops every linked project; this covers the
        pentest scheduler itself, including projects that were never linked to a
        challenge, and gates its tick from then on.
        """

        runtime = getattr(getattr(self.state, "config", None), "runtime", None)
        if not getattr(runtime, "diamond_pentest_mode", False):
            return
        orchestrator = self.state.orchestrator
        drain = getattr(orchestrator, "drain_pentest_projects", None)
        if not callable(drain):
            return
        closed = int(drain(reason="run_finished") or 0)
        self.store.append_run_event(run_id, "pentest.drained", {"closed": closed})

    def _stop_run_projects(self, run_id: str) -> None:
        orchestrator = self.state.orchestrator
        for challenge in self.store.challenges(run_id):
            if challenge.get("project_id"):
                if orchestrator is not None:
                    with suppress(Exception):
                        orchestrator.stop_project(challenge["project_id"])
                self._release_project_engine(challenge["project_id"])
        self._resolve_orphaned_jobs(run_id)

    def _resolve_orphaned_jobs(self, run_id: str) -> None:
        """Mark detached jobs 'lost' once their container is known to be gone.

        Deliberately ``lost`` and not ``exited``: the exit status was never
        recorded, so claiming one here would invent evidence. A reader must be
        able to tell "we do not know how this ended" from "it succeeded".
        """
        from backend.agent.jobs import AgentJobStore

        jobs = AgentJobStore(self.state.db)
        for assignment in self.store.assignments(run_id):
            with suppress(Exception):
                for job in jobs.mark_lost_for_session(assignment["session_id"]):
                    self.store.append_run_event(
                        run_id, "job.lost",
                        {
                            "job_id": job["id"],
                            "session_id": job["session_id"],
                            "command": job["command"][:500],
                        },
                    )

    def _expire_at_competition_end(self, run: dict) -> None:
        value = run["config_snapshot"]["workflow_spec"].get("ends_at")
        ends_at = _timestamp(value) if value else None
        if ends_at is None or ends_at > datetime.now(timezone.utc):
            return
        with self.state.db.connect() as connection:
            connection.execute(
                """UPDATE competition_challenges SET state='expired'
                   WHERE id IN (SELECT challenge_id FROM competition_run_challenges WHERE run_id=%s)
                   AND state NOT IN ('solved','expired','withdrawn','cancelled','exhausted')""",
                (run["id"],),
            )

    def _run_ends_at(self, run: dict) -> datetime | None:
        """Declared end of the task: platform/competition first, local guard last.

        ends_at is an absolute timestamp the competition or platform declares;
        when present it is authoritative and is never shortened here.
        duration_minutes is only a local guard: 0 disables it, and the config
        fallback run_deadline_guard_minutes is itself 0 by default, so a run
        normally ends when the queue drains or the platform closes the task.
        """

        spec = (run.get("config_snapshot") or {}).get("workflow_spec") or {}
        ends = _timestamp(spec.get("ends_at")) if spec.get("ends_at") else None
        if ends is not None:
            return ends
        try:
            minutes = float(spec.get("duration_minutes") or 0)
        except (TypeError, ValueError):
            minutes = 0.0
        if minutes <= 0:
            runtime = getattr(getattr(getattr(self, "state", None), "config", None), "runtime", None)
            try:
                minutes = float(getattr(runtime, "run_deadline_guard_minutes", 0) or 0)
            except (TypeError, ValueError):
                minutes = 0.0
        created = _timestamp(run.get("created_at"))
        if minutes > 0 and created is not None:
            return created + timedelta(minutes=minutes)
        return None

    def _validate_run_window(self, run: dict, platform=None) -> None:
        """Never let a local guard end the run before the declared window.

        A benchmark run in the 2026-10-25 replay carried a stale 180-minute
        local limit while the platform window was six hours, so the run stopped
        three hours early with fourteen challenges never started. When both a
        duration and a platform/competition window are known, the shorter local
        guard is promoted to the declared window and the mismatch is recorded.
        """

        spec = (run.get("config_snapshot") or {}).get("workflow_spec") or {}
        created = _timestamp(run.get("created_at"))
        if created is None:
            return
        try:
            local = float(spec.get("duration_minutes") or 0)
        except (TypeError, ValueError):
            local = 0.0
        if local <= 0:
            return
        declared = _timestamp(spec.get("ends_at")) if spec.get("ends_at") else None
        window_minutes: float | None = None
        source = ""
        if declared is not None:
            window_minutes = max(0.0, (declared - created).total_seconds() / 60.0)
            source = "competition"
        if window_minutes is None and platform is not None:
            method = getattr(platform, "window_minutes", None)
            if callable(method):
                with suppress(Exception):
                    value = method()
                    if value is not None:
                        window_minutes = float(value)
                        source = "platform"
        if window_minutes is None or local >= window_minutes:
            return
        adjusted = int(window_minutes) + (1 if float(window_minutes) % 1 else 0)
        local_end = created + timedelta(minutes=local)
        with suppress(Exception), self.state.db.connect() as connection:
            connection.execute(
                """UPDATE competition_runs
                   SET config_snapshot = jsonb_set(
                         config_snapshot, '{workflow_spec,duration_minutes}',
                         %s::jsonb, true)
                   WHERE id=%s""",
                (json.dumps(adjusted), run["id"]),
            )
        snapshot = run.get("config_snapshot")
        if isinstance(snapshot, dict):
            snapshot.setdefault("workflow_spec", {})["duration_minutes"] = adjusted
        self.store.append_run_event(
            run["id"], "run.window_mismatch",
            {
                "source": source or "declared",
                "local_guard_minutes": local,
                "window_minutes": round(window_minutes, 2),
                "promoted_to_minutes": adjusted,
                "local_ends_at": local_end.isoformat(),
                "declared_ends_at": declared.isoformat() if declared else None,
            },
        )

    def _enforce_deadline(self, run: dict) -> None:
        """Drain and finish the run when its task window is over.

        This is the local half of the platform deadline: the platform stops
        scoring at its own clock, so the last two minutes are spent stopping
        projects and closing containers rather than starting new work.
        """

        ends_at = self._run_ends_at(run)
        if ends_at is None:
            return
        now = datetime.now(timezone.utc)
        if now < ends_at - timedelta(seconds=self.deadline_grace_seconds):
            return
        if run["status"] in {"running", "paused"}:
            target = "draining" if run["status"] == "running" else "stopped"
            try:
                run = self.store.transition_run(
                    run["id"], target, revision=run["revision"], permit_active=True,
                )
            except CompetitionConflict:
                return
            self.store.append_run_event(
                run["id"], "run.deadline_reached",
                {"ends_at": ends_at.isoformat(), "status": target},
            )
            if target == "stopped":
                self._teardown_stopped_run(run["id"], run)
                self.store.append_run_event(run["id"], "run.stopped", {"reason": "deadline"})
                return
        if run["status"] != "draining":
            return
        self._finish_run(self.store.get_run(run["id"]), reason="deadline")

    def _stop_expired_challenges(self, run: dict) -> None:
        orchestrator = self.state.orchestrator
        platform = self._platform_for_run(run)
        for challenge in self.store.challenges(run["id"]):
            if challenge["state"] != "expired":
                continue
            with self.state.db.connect() as connection:
                claimed = connection.execute(
                    """UPDATE competition_challenges SET metadata=metadata || %s
                       WHERE id=%s AND state='expired'
                       AND COALESCE(metadata->>'expiry_cleanup_state','')<>'done'
                       AND (metadata->>'expiry_cleanup_after' IS NULL
                            OR (metadata->>'expiry_cleanup_after')::timestamptz<=now())
                       RETURNING id""",
                    (Jsonb({"expiry_cleanup_state": "running", "expiry_cleanup_after": (
                        datetime.now(timezone.utc) + timedelta(seconds=60)
                    ).isoformat()}), challenge["id"]),
                ).fetchone()
            if claimed is None:
                continue
            try:
                if challenge.get("project_id"):
                    if orchestrator is not None:
                        orchestrator.stop_project(challenge["project_id"])
                    self._release_project_engine(challenge["project_id"])
                if self._instance_ready(challenge["id"]):
                    self._stop_instance(run, challenge, platform=platform)
            except Exception as exc:
                _recovery_logger.debug("Challenge cleanup failed", exc_info=True)
                self.store.append_run_event(
                    run["id"], "challenge.cleanup_failed",
                    {"challenge_id": challenge["id"], "error": str(exc), "retry_after": 60},
                )
                continue
            with self.state.db.connect() as connection:
                connection.execute(
                    "UPDATE competition_challenges SET metadata=metadata || %s WHERE id=%s",
                    (Jsonb({"expiry_cleanup_state": "done"}), challenge["id"]),
                )

    def _release_external_solved(self, run: dict, challenge: dict) -> None:
        """Release local resources for a challenge solved outside this run."""
        orchestrator = self.state.orchestrator
        if challenge.get("project_id"):
            if orchestrator is not None:
                with suppress(Exception):
                    orchestrator.stop_project(challenge["project_id"])
            self._release_project_engine(challenge["project_id"])
        for assignment in self.store.assignments(run["id"], active_only=True):
            if assignment["challenge_id"] == challenge["id"]:
                self.store.release(
                    assignment["id"], assignment["lease_owner"], assignment["epoch"]
                )
        if self._instance_ready(challenge["id"]):
            self._stop_instance(run, challenge)

    def _advance_run_completion(self, run: dict) -> None:
        terminal = {"solved", "expired", "withdrawn", "cancelled", "exhausted"}
        challenges = self.store.challenges(run["id"])
        current = self.store.get_run(run["id"])
        ends_at = _timestamp(run["config_snapshot"]["workflow_spec"].get("ends_at"))
        before_declared_end = ends_at is not None and ends_at > datetime.now(timezone.utc)
        if current["status"] == "running" and challenges and not before_declared_end and all(
            item["state"] in terminal for item in challenges
        ):
            self._stop_run_projects(run["id"])
            self.store.release_run_assignments(run["id"])
            current = self.store.transition_run(
                run["id"], "draining", revision=current["revision"]
            )
            self.store.append_run_event(run["id"], "run.draining", {})
        if current["status"] != "draining":
            return
        with self.state.db.connect() as connection:
            outstanding = connection.execute(
                """SELECT 1 FROM competition_wp_jobs
                   WHERE run_id=%s AND status NOT IN ('done','failed') LIMIT 1""",
                (run["id"],),
            ).fetchone()
            occupied = connection.execute(
                """SELECT 1 FROM competition_assignments
                   WHERE run_id=%s AND released_at IS NULL LIMIT 1""",
                (run["id"],),
            ).fetchone()
        if not outstanding and not occupied:
            self._finish_run(self.store.get_run(run["id"]), reason="completed")

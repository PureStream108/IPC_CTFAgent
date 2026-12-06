from __future__ import annotations

from contextlib import suppress

from psycopg.errors import UndefinedColumn, UndefinedTable

from backend.competition.services.support import (
    _recovery_logger,
)
from backend.competition.store import CompetitionConflict


class SeatRecoveryMixin:
    """Worker liveness, seat recovery and durable message fallback.

    Uses the facade-owned state and locks; do not instantiate separately.
    """

    def _sweep_stale_jobs(self, run: dict) -> None:
        """Periodically close jobs whose process went silent (T5).

        ``_resolve_orphaned_jobs`` only fires on an explicit stop and only for a
        run's own seats.  A background job can also be orphaned mid-run -- its
        container removed, its process killed -- leaving a ``running`` row no
        poller will ever close.  This time-based sweep closes any job idle past
        the threshold as ``lost`` and records it once as ``job.swept_lost``.
        """
        from backend.agent.jobs import AgentJobStore

        try:
            jobs = AgentJobStore(self.state.db)
            swept = jobs.sweep_stale(idle_seconds=self._stale_job_seconds)
        except Exception as exc:
            _recovery_logger.debug('Error handled in _sweep_stale_jobs', exc_info=True)
            self.state.logger.project(
                "competition_job_sweep_failed", run["id"],
                error=f"{type(exc).__name__}: {exc}",
            )
            return
        for job in swept:
            self.store.append_run_event(
                run["id"], "job.swept_lost",
                {
                    "job_id": job["id"],
                    "session_id": job["session_id"],
                    "command": (job.get("command") or "")[:500],
                    "idle_seconds": self._stale_job_seconds,
                },
            )

    def _claim_project_engine(self, run: dict, project_id: str) -> bool:
        try:
            lease = self.store.claim_engine_lease(
                project_id, "competition", self.engine_owner, seconds=60
            )
        except (UndefinedColumn, UndefinedTable):
            return True
        except Exception as exc:
            _recovery_logger.debug('Error handled in _claim_project_engine', exc_info=True)
            self.store.append_run_event(
                run["id"], "engine.lease_error",
                {"project_id": project_id, "error": str(exc)},
            )
            return False
        if lease is not None:
            self._engine_epochs[project_id] = int(lease["engine_epoch"])
            self._engine_conflicts.discard((run["id"], project_id))
            return True
        key = (run["id"], project_id)
        if key not in self._engine_conflicts:
            self._engine_conflicts.add(key)
            self.store.append_run_event(
                run["id"], "engine.conflict",
                {
                    "project_id": project_id,
                    "requested": "competition",
                    "reason": "another scheduler owns the project",
                },
            )
        return False

    def _renew_project_engines(self, run: dict) -> None:
        for challenge in self.store.challenges(run["id"]):
            project_id = challenge.get("project_id")
            if not project_id:
                continue
            epoch = self._engine_epochs.get(project_id)
            if epoch is None:
                self._claim_project_engine(run, project_id)
                continue
            try:
                renewed = self.store.renew_engine_lease(
                    project_id, "competition", self.engine_owner,
                    epoch=epoch, seconds=60
                )
            except Exception:
                _recovery_logger.debug('Error handled in _renew_project_engines', exc_info=True)
                renewed = True
            if not renewed:
                self._claim_project_engine(run, project_id)

    def _release_project_engine(self, project_id: str) -> None:
        epoch = self._engine_epochs.pop(project_id, None)
        if epoch is None:
            return
        with suppress(Exception):
            self.store.release_engine_lease(
                project_id, "competition", self.engine_owner,
                epoch=epoch,
            )

    def _report_stalled_assignments(self, run: dict) -> None:
        """Grade every live seat and act on the ones that stopped progressing.

        Two distinct signals feed this:

        * ``stalled_run_assignments`` -- the worker's own lease lapsed, which
          ``heartbeat_run_assignments`` already declined to renew. Recording it
          turns an otherwise unexplained expiry into a diagnosable event.
        * the health view -- graded quiet time, which can escalate to
          cancelling a turn or handing the session to another Member.

        Everything here is best-effort: observability and recovery must never
        interrupt judging or release a live lease, so failures are logged and
        the next tick retries.
        """
        try:
            stalled = self.store.stalled_run_assignments(run["id"])
        except Exception as exc:
            _recovery_logger.debug('Error handled in _report_stalled_assignments', exc_info=True)
            self.state.logger.project(
                "competition_stall_probe_failed", run["id"],
                error=f"{type(exc).__name__}: {exc}",
            )
            return
        for assignment in stalled:
            if assignment["id"] in self._reported_stalls:
                continue
            self._reported_stalls.add(assignment["id"])
            self.store.append_run_event(
                run["id"], "assignment.stalled",
                {
                    "assignment_id": assignment["id"],
                    "challenge_id": assignment["challenge_id"],
                    "member": assignment["member"],
                    "role": assignment["role"],
                    "last_renewed_at": str(assignment.get("last_renewed_at")),
                },
            )
        live = {assignment["id"] for assignment in stalled}
        self._reported_stalls &= live
        self._run_session_watchdog(run)

    def _check_message_delivery(self, run: dict) -> None:
        """Fallback for recon that a live receiver session never consumed.

        建議3 (附属保险): the trunk fix is giving every seat an intent so its
        session actually runs and drains recon.  This is the safety net for the
        residual case where a session is live yet its message cursor stays put:
        a teammate's finding would otherwise sit in ``competition_messages``
        forever, invisible to the model.

        When a message addressed to a live seat is older than the grace window
        and still ahead of that seat's cursor, its payload is degraded into
        durable blackboard facts/hints on the receiver's project -- the same
        surface the model reads at the start of every turn -- and a
        ``competition.message_undelivered`` run event is written.  When a
        receiver's cursor later advances past a message we worried about, a
        ``competition.message_consumed`` metric event records that recovery.

        Best-effort throughout: a probe or injection failure is logged and the
        next tick retries; it must never interrupt judging or seat leases.
        """
        try:
            stranded = self.store.undelivered_messages(
                run["id"], older_than_seconds=self._message_delivery_window
            )
        except Exception as exc:
            _recovery_logger.debug('Error handled in _check_message_delivery', exc_info=True)
            self.state.logger.project(
                "competition_message_probe_failed", run["id"],
                error=f"{type(exc).__name__}: {exc}",
            )
            return
        for message in stranded:
            sequence = int(message["sequence"])
            session_id = message.get("receiver_session_id")
            if session_id and session_id not in self._receiver_cursors:
                self._receiver_cursors[session_id] = self._cursor_or_zero(session_id)
            if sequence in self._undelivered_injected:
                continue
            if self._degrade_recon_to_blackboard(run, message):
                self._undelivered_injected.add(sequence)
        live_sequences = {int(message["sequence"]) for message in stranded}
        for session_id in list(self._receiver_cursors):
            self._note_cursor(run, session_id)
        self._undelivered_injected &= live_sequences

    def _cursor_or_zero(self, session_id: str) -> int:
        try:
            return self.store.message_cursor(session_id)
        except Exception:
            _recovery_logger.debug('Error handled in _cursor_or_zero', exc_info=True)
            return 0

    def _note_cursor(self, run: dict, session_id: str) -> None:
        """Emit competition.message_consumed when a receiver cursor advances."""
        try:
            current = self.store.message_cursor(session_id)
        except Exception:
            _recovery_logger.debug('Error handled in _note_cursor', exc_info=True)
            return
        previous = self._receiver_cursors.get(session_id, 0)
        if current > previous:
            self.store.append_run_event(
                run["id"], "competition.message_consumed",
                {"session_id": session_id, "cursor": current, "previous": previous},
            )
        self._receiver_cursors[session_id] = current

    def _degrade_recon_to_blackboard(self, run: dict, message: dict) -> bool:
        """Inject a stranded recon payload into the receiver's blackboard.

        Returns True once the payload is durably recorded (or there is nothing
        actionable to record) so the caller stops retrying it; returns False on
        a transient failure so the next tick tries again.
        """
        from backend.blackboard import graph_store, node_store

        envelope = message.get("envelope") or {}
        payload = envelope.get("payload") if isinstance(envelope, dict) else None
        if not isinstance(payload, dict):
            payload = {}
        report = payload.get("report") if isinstance(payload.get("report"), dict) else {}
        receiver = message.get("receiver_member") or envelope.get("receiver_member_id") or "?"
        sender = envelope.get("sender_member_id") or report.get("member") or "teammate"
        challenge_id = message.get("challenge_id")
        try:
            with self.state.db.connect() as connection:
                row = connection.execute(
                    "SELECT project_id FROM competition_challenges WHERE id=%s",
                    (challenge_id,),
                ).fetchone()
                project_id = row["project_id"] if row else None
                if not project_id:
                    return True
                knowledge = [
                    str(item).strip()
                    for item in (report.get("knowledge") or [])
                    if str(item).strip()
                ]
                directions = [
                    str(item).strip()
                    for item in (report.get("directions") or [])
                    if str(item).strip()
                ]
                progress = str(report.get("progress") or "").strip()
                creator = f"recon:{sender}"
                recorded = False
                for item in knowledge[:8]:
                    graph_store.create_hint(
                        connection, project_id,
                        f"[teammate {sender}] {item}", creator,
                    )
                    recorded = True
                for item in directions[:4]:
                    graph_store.create_hint(
                        connection, project_id,
                        f"[teammate {sender} suggests] {item}", creator,
                    )
                    recorded = True
                if progress:
                    node_store.create_fact(
                        connection, project_id,
                        f"Undelivered teammate recon from {sender}: {progress}"[:4000],
                    )
                    recorded = True
                if not recorded:
                    return True
        except Exception as exc:
            _recovery_logger.debug('Error handled in _degrade_recon_to_blackboard', exc_info=True)
            self.state.logger.project(
                "competition_message_degrade_failed", run["id"],
                error=f"{type(exc).__name__}: {exc}", challenge_id=str(challenge_id),
            )
            return False
        self.store.append_run_event(
            run["id"], "competition.message_undelivered",
            {
                "sequence": int(message["sequence"]),
                "challenge_id": challenge_id,
                "receiver": receiver,
                "sender": sender,
                "session_id": message.get("receiver_session_id"),
                "age_seconds": self._message_delivery_window,
                "injected_hints": True,
            },
        )
        return True

    def _run_session_watchdog(self, run: dict) -> None:
        """Escalate quiet sessions: diagnose, then cancel, then hand off."""
        from backend.agent.watchdog import classify, diagnosis

        try:
            rows = self.store.run_session_health(run["id"])
        except Exception as exc:
            _recovery_logger.debug('Error handled in _run_session_watchdog', exc_info=True)
            self.state.logger.project(
                "competition_health_probe_failed", run["id"],
                error=f"{type(exc).__name__}: {exc}",
            )
            return
        for row in rows:
            if row.get("role") == "wp":
                continue
            verdict = classify(row)
            if not verdict.actionable:
                continue
            key = (row["assignment_id"], verdict.level)
            if key in self._watchdog_actions:
                continue
            self._watchdog_actions.add(key)
            self.store.append_run_event(
                run["id"], f"session.{verdict.level}",
                {
                    **diagnosis(row),
                    "assignment_id": row["assignment_id"],
                    "member": row.get("member"),
                    "challenge_id": row.get("challenge_id"),
                    "reason": verdict.reason,
                },
            )
            if verdict.level == "cancel":
                self._cancel_stalled_member(run, row)
            elif verdict.level == "handoff":
                self._handoff_stalled_seat(run, row)
        current = {row["assignment_id"] for row in rows}
        self._watchdog_actions = {
            item for item in self._watchdog_actions if item[0] in current
        }

    def _cancel_stalled_member(self, run: dict, row: dict) -> None:
        """Stop the in-flight turn, leaving the seat and transcript in place.

        The gentlest escalation that can actually change anything: the Member
        keeps its session and its findings and starts a fresh turn. If it was
        wedged in one provider call or tool, this is enough.
        """
        member = row.get("member")
        orchestrator = getattr(self.state, "orchestrator", None)
        stop = getattr(orchestrator, "stop_member", None) if orchestrator else None
        if not callable(stop) or not member:
            return
        try:
            stop(member)
        except Exception as exc:
            _recovery_logger.debug('Error handled in _cancel_stalled_member', exc_info=True)
            self.state.logger.project(
                "competition_turn_cancel_failed", run["id"],
                member=member, error=f"{type(exc).__name__}: {exc}",
            )

    def _handoff_stalled_seat(self, run: dict, row: dict) -> None:
        """Move the seat to an idle Member, keeping the session id.

        Keeping the session is the entire point: the replacement inherits every
        finding the stalled Member recorded instead of restarting the challenge
        from nothing.

        With no idle Member there is still one escalation left: rebuild the
        seat in place under a new epoch. Previously this branch only wrote
        ``session.handoff_skipped`` and the seat sat untouched — the last
        competition had stalled seats that never moved again.
        """
        replacement = self._idle_member(run)
        if replacement is None:
            self.store.append_run_event(
                run["id"], "session.handoff_skipped",
                {
                    "assignment_id": row["assignment_id"],
                    "reason": "no idle Member available to take the seat",
                },
            )
            self._rebuild_stalled_seat(run, row)
            return
        try:
            moved = self.store.handoff_assignment(
                row["assignment_id"], replacement, self.owner
            )
        except (CompetitionConflict, ValueError) as exc:
            self.store.append_run_event(
                run["id"], "session.handoff_failed",
                {"assignment_id": row["assignment_id"], "error": str(exc)},
            )
            return
        self.store.append_run_event(
            run["id"], "session.handed_off",
            {
                "assignment_id": moved["id"],
                "session_id": moved["session_id"],
                "previous_member": row.get("member"),
                "member": moved["member"],
                "epoch": moved["epoch"],
            },
        )
        self._restart_seat_project(run, moved)

    def _rebuild_stalled_seat(self, run: dict, row: dict) -> bool:
        """Re-seat the same Member under a new epoch and restart its project.

        The last resort when nobody else is free. Advancing the epoch fences
        out whatever the old worker was still doing and lets a fresh one claim
        the same session, so the transcript and every recorded finding survive.
        """
        member = row.get("member")
        if not member:
            return False
        try:
            rebuilt = self.store.handoff_assignment(
                row["assignment_id"], member, self.owner, require_stalled=False,
            )
        except (CompetitionConflict, ValueError) as exc:
            self.store.append_run_event(
                run["id"], "session.rebuild_failed",
                {"assignment_id": row["assignment_id"], "error": str(exc)},
            )
            return False
        self.store.append_run_event(
            run["id"], "session.rebuilt",
            {
                "assignment_id": rebuilt["id"],
                "session_id": rebuilt["session_id"],
                "member": rebuilt["member"],
                "epoch": rebuilt["epoch"],
                "reason": "stalled_seat_no_replacement",
            },
        )
        self._restart_seat_project(run, rebuilt)
        return True

    def rotate_stalled_seat(
        self, run_id: str, challenge_id: str, assignment_id: str, *,
        reason: str = "",
    ) -> bool:
        """Move a seat whose Member reported compaction without progress.

        The session (and its compacted summary) is deliberately preserved: a
        handoff keeps the durable transcript, and a same-Member rebuild only
        advances the epoch. The point is to change the worker or reset the
        attempt counter, not to throw away what the attempt learned.
        """
        try:
            run = self.store.get_run(run_id)
        except Exception:
            _recovery_logger.debug("rotation run lookup failed", exc_info=True)
            return False
        if not run or run.get("status") != "running":
            return False
        with self.state.db.connect() as connection:
            row = connection.execute(
                """SELECT a.* FROM competition_assignments a
                   WHERE a.id=%s AND a.released_at IS NULL""",
                (assignment_id,),
            ).fetchone()
        if row is None:
            return False
        reason = str(reason or "no_progress")[:120]
        try:
            replacement = self._idle_member(run)
            if replacement and replacement != row["member"]:
                moved = self.store.handoff_assignment(
                    assignment_id, replacement, self.owner, require_stalled=False,
                )
                self.store.append_run_event(
                    run_id, "session.rotated",
                    {
                        "assignment_id": assignment_id,
                        "challenge_id": challenge_id,
                        "previous_member": row["member"],
                        "member": moved["member"],
                        "epoch": moved["epoch"],
                        "reason": reason,
                    },
                )
                self._restart_seat_project(run, moved)
                return True
            self.store.append_run_event(
                run_id, "session.rotation_rebuilt",
                {
                    "assignment_id": assignment_id,
                    "challenge_id": challenge_id,
                    "member": row["member"],
                    "reason": reason,
                },
            )
            return self._rebuild_stalled_seat(
                run,
                {
                    "assignment_id": assignment_id,
                    "challenge_id": challenge_id,
                    "member": row["member"],
                },
            )
        except Exception as exc:
            _recovery_logger.debug("rotation failed", exc_info=True)
            self.store.append_run_event(
                run_id, "session.rotation_failed",
                {
                    "assignment_id": assignment_id,
                    "reason": reason,
                    "error": f"{type(exc).__name__}: {exc}",
                },
            )
            return False

    def _restart_seat_project(self, run: dict, assignment: dict) -> None:
        """Ask the orchestrator to launch work for a seat that just moved.

        A new epoch alone does not start anything: the recovery only completes
        when the project is dispatched again, which is what turns a seat the
        watchdog repaired into a Member that is actually running.
        """
        orchestrator = getattr(self.state, "orchestrator", None)
        start = getattr(orchestrator, "start_project_async", None) if orchestrator else None
        if not callable(start):
            return
        try:
            with self.state.db.connect() as connection:
                challenge = connection.execute(
                    "SELECT project_id FROM competition_challenges WHERE id=%s",
                    (assignment["challenge_id"],),
                ).fetchone()
        except Exception:
            _recovery_logger.debug('Error handled in _restart_seat_project', exc_info=True)
            return
        project_id = challenge["project_id"] if challenge else None
        if not project_id:
            return
        try:
            start(project_id)
        except Exception as exc:
            _recovery_logger.debug('Error handled in _restart_seat_project', exc_info=True)
            self.store.append_run_event(
                run["id"], "session.recovery_start_failed",
                {
                    "assignment_id": assignment["id"],
                    "project_id": project_id,
                    "error": f"{type(exc).__name__}: {exc}",
                },
            )
            return
        self.store.append_run_event(
            run["id"], "session.recovered",
            {
                "assignment_id": assignment["id"],
                "session_id": assignment["session_id"],
                "member": assignment["member"],
                "epoch": assignment["epoch"],
                "project_id": project_id,
            },
        )

    def _idle_member(self, run: dict) -> str | None:
        """Pick a Member holding no seat in any live run.

        Scoping this to one run was wrong: a Member seated on another live run
        is not idle, and handing it a second seat means the receiving seat gets
        a Member that cannot write (one seat per Member is enforced by a unique
        index), so the handoff silently achieved nothing.
        """
        from backend.core.config import MEMBER_NAMES

        taken = {
            assignment["member"]
            for assignment in self.store.assignments(run["id"], active_only=True)
        }
        try:
            with self.state.db.connect() as connection:
                rows = connection.execute(
                    """SELECT DISTINCT a.member
                         FROM competition_assignments a
                         JOIN competition_runs r ON r.id=a.run_id
                        WHERE a.released_at IS NULL
                          AND r.status NOT IN ('finished','stopped')""",
                ).fetchall()
            taken.update(row["member"] for row in rows)
        except Exception:
            _recovery_logger.debug('Error handled in _idle_member', exc_info=True)
        for name in MEMBER_NAMES:
            if name not in taken:
                return name
        return None

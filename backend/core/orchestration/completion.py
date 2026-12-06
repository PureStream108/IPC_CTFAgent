from __future__ import annotations

import threading
from contextlib import suppress

from backend.blackboard import graph_store
from backend.core.archive import archive_completed_project
from backend.core.flag_stats import account_for_project
from backend.core.ipc import (
    accept_verified_flag,
    lock_project_completion,
    requires_platform_verdict,
    verify_flag,
)
from backend.core.lifecycle import LifecycleError
from backend.core.memory_writer import write_memory
from backend.core.orchestration.support import (
    PostprocessLeaseLost,
    _recovery_logger,
)
from backend.core.postprocess_store import (
    claim_next_job,
    complete_job,
    enqueue_postprocess,
    fail_job,
    lock_job,
    recover_expired_jobs,
    renew_job,
)
from backend.core.wp_writer import persist_validated_writeup
from backend.platform.errors import (
    PlatformError,
    PlatformPreflightError,
    PlatformRateLimitError,
)


class ProjectCompletionMixin:
    """Verified project completion, platform judging and fenced postprocessing.

    Uses the facade-owned state and locks; do not instantiate separately.
    """

    def on_flag_found(self, project_id: str) -> None:
        if self._competition_project(project_id):
            competition = getattr(self.state, "competition", None)
            if competition is not None:
                competition.wake()
            return
        with self._lock:
            if project_id in self._completing:
                return
            self._completing.add(project_id)
        try:
            async_verdict = self._finalize(project_id)
        except Exception:
            with self._lock:
                self._completing.discard(project_id)
            raise
        if not async_verdict:
            with self._lock:
                self._completing.discard(project_id)

    def _finalize(self, project_id: str) -> bool:
        """Close out a reported Flag.

        Returns True when an asynchronous platform-verdict job took over and
        now owns the ``_completing`` guard; the job clears it on exit.
        """

        with self._lock:
            members = list(self._members.get(project_id, {}).values())
        for member in members:
            member.stop()

        if self.lifecycle.status(project_id) == "running":
            with suppress(LifecycleError):
                self.lifecycle.transition(project_id, "flag_found")

        if self._platform_verdict_needed(project_id):
            return self._dispatch_platform_verdict(project_id)
        self._finalize_local(project_id)
        return False

    def _finalize_local(self, project_id: str) -> None:
        state = self.state
        verdict = verify_flag(state.db, project_id)
        if not verdict["ok"]:
            state.logger.project("ipc_verification_failed", project_id, reasons=verdict["reasons"])
            with state.db.connect() as connection:
                connection.execute(
                    "UPDATE projects SET status = 'failed', terminal_reason = %s, updated_at = now() "
                    "WHERE id = %s AND status <> 'solved'",
                    ("; ".join(verdict["reasons"]), project_id),
                )
            self.stop_project(project_id)
            return
        self._commit_solved(project_id, verdict["flag"], source="orchestrator")

    def _commit_solved(self, project_id: str, flag: str, *, source: str) -> None:
        """Accept a verified Flag and run the solved close-out pipeline."""

        state = self.state
        with state.db.connect() as connection:
            solved = accept_verified_flag(
                connection,
                project_id,
                flag,
                source=source,
            )
            enqueue_postprocess(connection, project_id)
            row = graph_store.get_project_row(connection, project_id)
            already_broadcast = connection.execute(
                "SELECT 1 FROM broadcasts WHERE project_id = %s LIMIT 1", (project_id,)
            ).fetchone()
            if row is not None and already_broadcast is None:
                graph_store.add_broadcast(
                    connection, project_id, row["title"], row["flag"] or ""
                )

        state.logger.project("solved", project_id, flag=solved["flag"])
        self._set_runtime_phase(project_id, "solved")
        self.stop_project(project_id)
        self._dispatch_postprocess()

    def _platform_verdict_needed(self, project_id: str) -> bool:
        with self.state.db.connect() as conn:
            row = graph_store.get_project_row(conn, project_id)
        return requires_platform_verdict(row)

    def _dispatch_platform_verdict(self, project_id: str) -> bool:
        with self.state.db.connect() as connection:
            project = graph_store.get_project_row(connection, project_id)
        platform = str(project["platform"] or "").strip() if project else ""
        client = (
            getattr(self.state, "platform_clients", {}).get(platform)
            if platform
            else None
        )
        if not project or client is None:
            with self._lock:
                already_logged = project_id in self._verdict_deferred_logged
                self._verdict_deferred_logged.add(project_id)
            if not already_logged:
                self.state.logger.project(
                    "platform_verdict_deferred",
                    project_id,
                    reason=(
                        f"platform verdict client is not configured for {platform!r}"
                        if platform
                        else "project is not linked to a platform"
                    ),
                )
            return False
        with self._lock:
            self._verdict_deferred_logged.discard(project_id)
        self._set_runtime_phase(project_id, "judging")
        self.executor.submit(self._run_platform_verdict, project_id)
        return True

    def _run_platform_verdict(self, project_id: str) -> None:
        try:
            self._judge_pending_submissions(project_id)
        except Exception as exc:
            _recovery_logger.debug('Error handled in _run_platform_verdict', exc_info=True)
            self.state.logger.project(
                "platform_verdict_crashed",
                project_id,
                error=f"{type(exc).__name__}: {exc}",
            )
            with suppress(Exception), self.state.db.connect() as conn:
                conn.execute(
                    "UPDATE flag_submissions SET status = 'unknown' "
                    "WHERE project_id = %s AND status = 'judging'",
                    (project_id,),
                )
        finally:
            with self._lock:
                self._completing.discard(project_id)

    def _judge_pending_submissions(self, project_id: str) -> None:
        while not self._stop.is_set():
            submission = None
            with self.state.db.connect() as conn:
                row = graph_store.get_project_row(conn, project_id)
                platform = str(row["platform"] or "").strip() if row else ""
                client = (
                    getattr(self.state, "platform_clients", {}).get(platform)
                    if platform
                    else None
                )
                if client is not None:
                    conn.execute(
                        "UPDATE flag_submissions SET status = 'unknown' "
                        "WHERE project_id = %s AND status = 'judging'",
                        (project_id,),
                    )
                    if conn.execute(
                        "SELECT 1 FROM flag_submissions WHERE project_id=%s AND status='unknown' LIMIT 1",
                        (project_id,),
                    ).fetchone():
                        self.state.logger.project(
                            "platform_verdict_needs_reconciliation", project_id
                        )
                        return
                    submission = conn.execute(
                        """
                        UPDATE flag_submissions SET status = 'judging'
                        WHERE id = (
                            SELECT id FROM flag_submissions
                            WHERE project_id = %s AND status = 'pending'
                            ORDER BY id LIMIT 1
                        )
                        RETURNING id, normalized_flag
                        """,
                        (project_id,),
                    ).fetchone()
            if client is None:
                self.state.logger.project(
                    "platform_verdict_deferred",
                    project_id,
                    reason=f"platform verdict client is not configured for {platform!r}",
                )
                return
            if submission is None:
                self._resume_after_verdict(project_id, reason="no pending flag submissions")
                return
            external_id = str(row["external_id"] or "") if row else ""
            verdict, detail = self._submit_to_platform(
                client, external_id, submission["normalized_flag"], platform
            )
            if verdict == "correct":
                self._verdict_unknown_attempts.pop(project_id, None)
                self._commit_solved(
                    project_id,
                    submission["normalized_flag"],
                    source=f"platform:{platform}",
                )
                return
            if verdict == "wrong":
                self._verdict_unknown_attempts.pop(project_id, None)
                self._reject_submission(project_id, row, submission, detail)
                continue
            with self.state.db.connect() as conn:
                attempts = self._verdict_unknown_attempts.get(project_id, 0) + 1
                self._verdict_unknown_attempts[project_id] = attempts
                if attempts < self._VERDICT_MAX_UNKNOWN_ATTEMPTS:
                    conn.execute(
                        "UPDATE flag_submissions SET status='pending',error=%s WHERE id=%s",
                        (detail, submission["id"]),
                    )
                else:
                    conn.execute(
                        "UPDATE flag_submissions SET status='error',error=%s WHERE id=%s",
                        (detail, submission["id"]),
                    )
            if attempts < self._VERDICT_MAX_UNKNOWN_ATTEMPTS:
                self.state.logger.project(
                    "platform_verdict_retry_deferred", project_id,
                    error=detail, attempt=attempts,
                )
            else:
                self._verdict_unknown_attempts.pop(project_id, None)
                self._resume_after_verdict(
                    project_id, reason="platform verdict retries exhausted"
                )
            return

    def _submit_to_platform(
        self, client, external_id: str, flag: str, platform: str
    ) -> tuple[str, str]:
        """Ask the platform judge about one candidate.

        Returns ``(verdict, detail)`` where verdict is ``correct``, ``wrong``
        or ``unknown`` (transient failure: quota, network, judge timeout).
        """

        try:
            challenge_id = int(external_id)
        except (TypeError, ValueError):
            return (
                "unknown",
                f"external_id {external_id!r} is not a {platform} challenge id",
            )
        try:
            submission = client.submit_flag(challenge_id, flag)
        except PlatformPreflightError as exc:
            if "already solved" in str(exc):
                return "unknown", "platform already solved externally; candidate remains unverified"
            return "unknown", f"submit preflight failed: {exc}"
        except PlatformRateLimitError as exc:
            return "unknown", str(exc)
        except PlatformError as exc:
            return "unknown", f"platform submit failed: {exc}"
        except Exception as exc:
            _recovery_logger.debug('Error handled in _submit_to_platform', exc_info=True)
            return "unknown", f"{type(exc).__name__}: {exc}"
        solved = submission.get("solved") if isinstance(submission, dict) else None
        if solved is True:
            return "correct", str(submission.get("result") or "accepted")
        if solved is False:
            return "wrong", str(submission.get("result") or "rejected")
        return "unknown", "platform judge did not answer before the poll timeout"

    def _reject_submission(self, project_id: str, project_row, submission, detail: str) -> None:
        with self.state.db.connect() as conn:
            conn.execute(
                "UPDATE flag_submissions SET status = 'rejected', error = %s WHERE id = %s",
                (detail, submission["id"]),
            )
            account = account_for_project(conn, project_id)
        self.state.logger.project(
            "platform_flag_rejected",
            project_id,
            external_id=project_row["external_id"] if project_row else None,
            verdict=detail,
        )
        if account.disproves_claim():
            self.state.logger.project(
                "flag_claim_disproved",
                project_id,
                verified=account.verified,
                rejected=account.rejected,
                rejected_values=list(account.rejected_values),
            )
        if project_row is not None:
            try:
                category = str(project_row["category"] or "misc")
                self.state.memory.add(
                    "lessons",
                    title=f"{project_row['title']}: platform rejected flag",
                    content=(
                        f"Platform rejected candidate flag '{submission['normalized_flag']}' "
                        f"for challenge '{project_row['title']}' "
                        f"(external_id={project_row['external_id']}). Verdict: {detail}"
                    ),
                    tags=[category, "rejected-flag"],
                    project_id=project_id,
                    source="platform",
                )
            except Exception as exc:
                _recovery_logger.debug('Error handled in _reject_submission', exc_info=True)
                self.state.logger.project(
                    "rejected_flag_memory_failed",
                    project_id,
                    error=f"{type(exc).__name__}: {exc}",
                )

    def _resume_after_verdict(self, project_id: str, *, reason: str) -> None:
        if self.lifecycle.status(project_id) != "flag_found":
            return
        with suppress(LifecycleError):
            self.lifecycle.transition(project_id, "running")
        self._set_runtime_phase(project_id, "running")
        self.state.logger.project("platform_verdict_resumed", project_id, reason=reason)

    def _dispatch_postprocess(self) -> None:
        with self._lock:
            if self._stop.is_set():
                return
            if self._postprocess_future is not None and not self._postprocess_future.done():
                return
            self._postprocess_future = self.executor.submit(self._drain_postprocess_jobs)

    def _drain_postprocess_jobs(self) -> None:
        while not self._stop.is_set():
            with self.state.db.connect() as connection:
                recover_expired_jobs(connection)
                job = claim_next_job(
                    connection,
                    self.state.instance_id,
                    lease_seconds=self._POSTPROCESS_LEASE_SECONDS,
                    writeups_enabled=bool(
                        getattr(self.state.config, "wp_enabled", True)
                    ),
                )
            if job is None:
                return
            heartbeat_stop = threading.Event()
            lease_lost = threading.Event()
            heartbeat = threading.Thread(
                target=self._heartbeat_postprocess_job,
                args=(job, heartbeat_stop, lease_lost),
                name=f"ipc-postprocess-heartbeat-{job.id}",
                daemon=True,
            )
            heartbeat.start()
            try:
                prepared = self._prepare_postprocess_job(job)
            except Exception as exc:
                _recovery_logger.debug('Error handled in _drain_postprocess_jobs', exc_info=True)
                heartbeat_stop.set()
                heartbeat.join()
                error = f"{type(exc).__name__}: {exc}"
                with self.state.db.connect() as connection:
                    failed = fail_job(connection, job, error)
                if failed:
                    self.state.logger.project(
                        f"{job.kind}_postprocess_failed",
                        job.project_id,
                        attempt=job.attempts,
                        error=error,
                    )
                else:
                    self._log_stale_postprocess_job(job, stage="failure")
                continue

            heartbeat_stop.set()
            heartbeat.join()
            if lease_lost.is_set():
                self._log_stale_postprocess_job(job, stage="prepare")
                continue

            try:
                self._commit_postprocess_job(job, prepared)
            except PostprocessLeaseLost:
                self._log_stale_postprocess_job(job, stage="commit")
            except Exception as exc:
                _recovery_logger.debug('Error handled in _drain_postprocess_jobs', exc_info=True)
                error = f"{type(exc).__name__}: {exc}"
                with self.state.db.connect() as connection:
                    failed = fail_job(connection, job, error)
                if failed:
                    self.state.logger.project(
                        f"{job.kind}_postprocess_failed",
                        job.project_id,
                        attempt=job.attempts,
                        error=error,
                    )
                else:
                    self._log_stale_postprocess_job(job, stage="commit_failure")
            else:
                self.state.logger.project(
                    f"{job.kind}_postprocess_completed",
                    job.project_id,
                    attempt=job.attempts,
                )

    def _heartbeat_postprocess_job(self, job, stop: threading.Event, lost: threading.Event) -> None:
        interval = max(1, self._POSTPROCESS_LEASE_SECONDS // 3)
        while not stop.wait(interval):
            try:
                with self.state.db.connect() as connection:
                    renewed = renew_job(
                        connection,
                        job,
                        lease_seconds=self._POSTPROCESS_LEASE_SECONDS,
                    )
            except Exception as exc:
                _recovery_logger.debug('Error handled in _heartbeat_postprocess_job', exc_info=True)
                self.state.logger.project(
                    "postprocess_heartbeat_error",
                    job.project_id,
                    kind=job.kind,
                    job_id=job.id,
                    error=f"{type(exc).__name__}: {exc}",
                )
                continue
            if not renewed:
                lost.set()
                return

    def _prepare_postprocess_job(self, job):
        if job.kind == "writeup":
            return self.diamond.generate_wp_content(job.project_id)
        if job.kind in ("memory", "archive"):
            return None
        raise ValueError(f"unknown postprocess job kind: {job.kind}")

    def _commit_postprocess_job(self, job, prepared):
        rollback_file = None
        written_memories = []
        try:
            with self.state.db.connect() as connection:
                lock_project_completion(connection, job.project_id)
                if not lock_job(
                    connection,
                    job,
                    lease_seconds=self._POSTPROCESS_LEASE_SECONDS,
                ):
                    raise PostprocessLeaseLost(
                        f"postprocess lease lost for job {job.id}"
                    )

                if job.kind == "writeup":
                    content, expected_flag = prepared
                    path, rollback_file = persist_validated_writeup(
                        connection,
                        job.project_id,
                        self.state.wp_dir,
                        content,
                        expected_flag=expected_flag,
                    )
                elif job.kind == "memory":
                    written = write_memory(
                        self.state.db,
                        job.project_id,
                        self.state.memory,
                        connection=connection,
                        mirror=False,
                    )
                    written_memories = written
                elif job.kind == "archive":
                    archive = archive_completed_project(
                        self.state,
                        job.project_id,
                        connection=connection,
                    )
                else:
                    raise ValueError(f"unknown postprocess job kind: {job.kind}")

                if not complete_job(connection, job, lease_locked=True):
                    raise PostprocessLeaseLost(
                        f"postprocess lease expired while committing job {job.id}"
                    )
                row = graph_store.get_project_row(connection, job.project_id)
                if row is not None and row["postprocess_status"] == "completed":
                    self.diamond.draw_completion(job.project_id, connection=connection)
        except Exception:
            if rollback_file is not None:
                rollback_file()
            raise
        if written_memories and self.state.memory.export_dir is not None:
            for memory in written_memories:
                try:
                    self.state.memory._mirror_to_disk(memory)
                except Exception as exc:
                    _recovery_logger.debug('Error handled in _commit_postprocess_job', exc_info=True)
                    self.state.logger.project(
                        "memory_mirror_failed",
                        job.project_id,
                        memory=memory.id,
                        error=f"{type(exc).__name__}: {exc}",
                    )
        if job.kind == "writeup":
            self.state.logger.project("wp_written", job.project_id, path=path)
        elif job.kind == "memory":
            self.state.logger.memory(
                "experience_written", job.project_id, count=len(written_memories)
            )
        elif job.kind == "archive":
            self.state.logger.project(
                "outputs_archived",
                job.project_id,
                wp_filename=archive["wp_filename"],
                log_filename=archive["log_filename"],
            )
        return row

    def _log_stale_postprocess_job(self, job, *, stage: str) -> None:
        self.state.logger.project(
            "postprocess_result_discarded",
            job.project_id,
            kind=job.kind,
            job_id=job.id,
            attempt=job.attempts,
            stage=stage,
        )

from __future__ import annotations

import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import suppress
from typing import Any

from psycopg.types.json import Jsonb

from backend.competition.services.support import (
    _recovery_logger,
)


class InstanceCleanupMixin:
    """Bounded instance teardown, drain and deferred stop retries.

    Uses the facade-owned state and locks; do not instantiate separately.
    """

    def _abandon_instance(self, run_id: str, challenge_id: str, *, reason: str) -> bool:
        """Give up on one instance stop and record why, at most once.

        ``stop_abandoned`` is a legal instance state (migration 20261113_0018):
        the platform refused the stop or outlived the drain budget, so the row
        must stop being a retry candidate. It is never counted as stopped.
        """

        changed = 0
        with suppress(Exception), self.state.db.connect() as connection:
            changed = connection.execute(
                """UPDATE competition_instances
                   SET state = 'stop_abandoned', updated_at = now(),
                       metadata = metadata || %s
                   WHERE challenge_id = %s AND state <> 'stop_abandoned'""",
                (Jsonb({"stop_abandoned_reason": str(reason)[:200]}), challenge_id),
            ).rowcount
        if changed and not self._run_is_terminal(run_id):
            with suppress(Exception):
                self.store.append_run_event(
                    run_id, "instance.stop_abandoned",
                    {"challenge_id": challenge_id, "reason": str(reason)[:200]},
                )
        return bool(changed)

    def _drain_instances(self, run: dict, *, abandon: bool = False) -> dict[str, Any]:
        """Stop every owned instance concurrently before the run is finished.

        The drain half of drain-then-finish. The run gate is already closed by
        the caller, so a slow platform stop is the only thing between the close
        and ``run.finished``. Concurrency and the whole budget are bounded; an
        instance still stopping when the budget expires is marked
        ``stop_abandoned`` and counted in the summary -- never silently dropped.
        """

        run_id = run["id"]
        started = time.monotonic()
        with self.state.db.connect() as connection:
            instances = connection.execute(
                """SELECT challenge_id, external_id, state FROM competition_instances
                   WHERE run_id=%s AND owned=true
                     AND state NOT IN ('stopped','expired','stop_abandoned')
                   ORDER BY challenge_id""",
                (run_id,),
            ).fetchall()
        summary: dict[str, Any] = {
            "total": len(instances),
            "stopped": 0,
            "abandoned": 0,
            "timeout": False,
            "platform_closed": bool(abandon),
            "elapsed_ms": 0,
        }
        if not instances:
            self.store.append_run_event(run_id, "run.drain_summary", dict(summary))
            return summary
        if abandon:
            for row in instances:
                self._abandon_instance(run_id, row["challenge_id"], reason="platform_closed")
                summary["abandoned"] += 1
            summary["elapsed_ms"] = int((time.monotonic() - started) * 1000)
            self.store.append_run_event(run_id, "run.drain_summary", dict(summary))
            return summary
        runtime = getattr(self.state.config, "runtime", None)
        try:
            budget = max(0.0, float(getattr(runtime, "run_drain_budget_seconds", 300) or 0))
        except (TypeError, ValueError):
            budget = 300.0
        try:
            concurrency = max(1, int(getattr(runtime, "run_drain_concurrency", 10) or 10))
        except (TypeError, ValueError):
            concurrency = 10
        platform = self._platform_for_run(run)
        executor = ThreadPoolExecutor(
            max_workers=min(concurrency, len(instances)),
            thread_name_prefix="ipc-drain",
        )
        futures: dict[Any, str] = {}
        try:
            for row in instances:
                challenge = {"id": row["challenge_id"], "external_id": row["external_id"]}
                with suppress(Exception), self.state.db.connect() as connection:
                    connection.execute(
                        """UPDATE competition_instances
                           SET state='stop_pending', updated_at=now()
                           WHERE challenge_id=%s
                             AND state NOT IN ('stopped','expired','stop_abandoned')""",
                        (row["challenge_id"],),
                    )
                future = executor.submit(
                    self._stop_instance, run, challenge, platform=platform
                )
                futures[future] = row["challenge_id"]
            deadline = started + budget
            pending = set(futures)
            while pending:
                if run_id in self._closed_runs:
                    summary["platform_closed"] = True
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    summary["timeout"] = True
                    break
                done, pending = wait(
                    pending, timeout=remaining, return_when=FIRST_COMPLETED
                )
                for future in done:
                    challenge_id = futures[future]
                    try:
                        stopped = bool(future.result())
                    except Exception:
                        stopped = False
                    if stopped:
                        summary["stopped"] += 1
                    else:
                        self._abandon_instance(run_id, challenge_id, reason="stop_failed")
                        summary["abandoned"] += 1
            if pending:
                for future in pending:
                    future.cancel()
                    self._abandon_instance(
                        run_id, futures[future],
                        reason="platform_closed" if summary["platform_closed"] else "drain_timeout",
                    )
                    summary["abandoned"] += 1
        finally:
            executor.shutdown(wait=False, cancel_futures=True)
        summary["elapsed_ms"] = int((time.monotonic() - started) * 1000)
        with suppress(Exception):
            self.store.append_run_event(run_id, "run.drain_summary", dict(summary))
        return summary

    def _stop_owned_instances(self, run: dict) -> None:
        """Ask the platform to close every owned container without blocking the tick.

        The platform call is the slow half of a slot handoff; submitting it to
        the bounded stop pool lets the same tick start the next challenge while
        the old container is going away. Failures are recorded as
        stop_pending and retried by _retry_pending_instance_stops.
        """

        platform = self._platform_for_run(run)
        with self.state.db.connect() as connection:
            instances = connection.execute(
                """SELECT * FROM competition_instances
                   WHERE run_id=%s AND owned=true
                     AND state NOT IN ('stopped','expired','stop_abandoned')""",
                (run["id"],),
            ).fetchall()
        futures = []
        for instance in instances:
            challenge = {
                "id": instance["challenge_id"], "external_id": instance["external_id"],
            }
            with suppress(Exception), self.state.db.connect() as connection:
                connection.execute(
                    """UPDATE competition_instances
                       SET state='stop_pending',updated_at=now()
                       WHERE challenge_id=%s
                         AND state NOT IN ('stopped','expired','stop_abandoned')""",
                    (challenge["id"],),
                )
            try:
                futures.append(
                    self._stop_pool.submit(
                        self._stop_instance, run, challenge, platform=platform,
                    )
                )
            except RuntimeError:
                self._stop_instance(run, challenge, platform=platform)
        deadline = time.monotonic() + 60
        for future in futures:
            with suppress(Exception):
                future.result(timeout=max(1.0, deadline - time.monotonic()))

    def _submit_stop(self, run: dict, challenge: dict, *, platform=None) -> bool:
        """Mark the slot as closing now and stop it on the bounded pool."""

        platform = platform or self._platform_for_run(run)
        with suppress(Exception), self.state.db.connect() as connection:
            connection.execute(
                """UPDATE competition_instances
                   SET state='stop_pending',updated_at=now()
                   WHERE challenge_id=%s
                     AND state NOT IN ('stopped','expired','stop_abandoned')""",
                (challenge["id"],),
            )
        try:
            self._stop_pool.submit(self._stop_instance, run, challenge, platform=platform)
            return True
        except RuntimeError:
            return self._stop_instance(run, challenge, platform=platform)

    @staticmethod
    def _instance_already_finished(exc: Exception) -> bool:
        """True when the platform says the task is already gone.

        TSecBench answers a stop for a finished task with HTTP 409
        invalid_state / already finished. That is an idempotent success, not a
        retryable failure.
        """

        text = str(exc).lower()
        return "409" in text and ("already finished" in text or "invalid_state" in text)

    def _append_run_event_live(self, run_id: str, kind: str, payload: dict) -> None:
        """Append an event only while the run is not yet terminal.

        A stop call can still be in flight when the drain budget expires. Its
        late completion updates the instance row, but must not append events
        after ``run.finished``; ``run.summary.post_finish_events`` is the guard
        that proves the invariant, so a race may not silently violate it.
        """

        if self._run_is_terminal(run_id):
            return
        with suppress(Exception):
            self.store.append_run_event(run_id, kind, payload)

    def _stop_instance(self, run: dict, challenge: dict, *, platform=None) -> bool:
        platform = platform or self._platform_for_run(run)
        self._append_run_event_live(
            run["id"], "instance.stop_requested", {"challenge_id": challenge["id"]},
        )
        started = time.monotonic()
        try:
            platform.stop_instance(challenge["external_id"])
        except Exception as exc:
            _recovery_logger.debug('Error handled in _stop_instance', exc_info=True)
            if self._instance_already_finished(exc):
                # Idempotent success: the platform task is gone, so the local
                # row must stop being a retry candidate.
                with suppress(Exception), self.state.db.connect() as connection:
                    connection.execute(
                        "UPDATE competition_instances SET state='stopped',"
                        " updated_at=now() WHERE challenge_id=%s",
                        (challenge["id"],),
                    )
                self._append_run_event_live(
                    run["id"], "instance.stop_idempotent",
                    {"challenge_id": challenge["id"], "error": str(exc)[:300]},
                )
                return True
            if self._is_platform_closed(exc):
                self._note_platform_closed(run["id"], exc)
            with self.state.db.connect() as connection:
                connection.execute(
                    """UPDATE competition_instances
                       SET state='stop_pending',
                           metadata = metadata || %s
                             || jsonb_build_object('stop_attempts',
                                  COALESCE((metadata->>'stop_attempts')::int, 0) + 1),
                           updated_at=now()
                       WHERE challenge_id=%s""",
                    (Jsonb({"stop_error": str(exc)}), challenge["id"]),
                )
            self._append_run_event_live(
                run["id"], "instance.stop_failed",
                {"challenge_id": challenge["id"], "error": str(exc)},
            )
            return False
        stop_ms = int((time.monotonic() - started) * 1000)
        with self.state.db.connect() as connection:
            connection.execute(
                """UPDATE competition_instances SET state='stopped',updated_at=now()
                   WHERE challenge_id=%s""",
                (challenge["id"],),
            )
        self._slot_free_at[challenge["id"]] = time.monotonic()
        self._append_run_event_live(
            run["id"], "instance.stopped",
            {"challenge_id": challenge["id"], "stop_ms": stop_ms},
        )
        return True

    def _retry_pending_instance_stops(self) -> None:
        runtime = getattr(getattr(self.state, "config", None), "runtime", None)
        limit = int(getattr(runtime, "stop_retry_limit", 3) or 3)
        # Observability for the terminal gate: a run that already finished or
        # stopped must never drive another stop retry. Report any row that is
        # still pending once per (run, status) instead of retrying forever.
        with suppress(Exception), self.state.db.connect() as connection:
            gated = connection.execute(
                """SELECT i.run_id, r.status, count(*) AS pending,
                          max(EXTRACT(EPOCH FROM (now()-i.updated_at))/60) AS age_minutes
                   FROM competition_instances i
                   JOIN competition_runs r ON r.id=i.run_id
                   WHERE i.state='stop_pending' AND r.status IN ('finished','stopped')
                   GROUP BY i.run_id, r.status"""
            ).fetchall()
        for row in gated:
            key = (row["run_id"], row["status"])
            if key in self._sweeper_gated_runs:
                continue
            self._sweeper_gated_runs.add(key)
            with suppress(Exception):
                self.store.append_run_event(
                    row["run_id"], "sweeper.gated",
                    {
                        "run_id": row["run_id"],
                        "status": row["status"],
                        "pending": int(row["pending"] or 0),
                        "age_minutes": round(float(row["age_minutes"] or 0), 2),
                    },
                )
        with self.state.db.connect() as connection:
            rows = connection.execute(
                """SELECT i.challenge_id,i.external_id,i.run_id,r.workflow_id,i.metadata
                   FROM competition_instances i
                   JOIN competition_runs r ON r.id=i.run_id
                   WHERE i.state='stop_pending'
                     AND r.status NOT IN ('finished','stopped')
                     AND i.updated_at <= now() - interval '60 seconds'
                   ORDER BY i.updated_at LIMIT 20"""
            ).fetchall()
        for row in rows:
            attempts = int((row.get("metadata") or {}).get("stop_attempts") or 0)
            if attempts >= limit:
                # Give up loudly instead of retrying a stop the platform will
                # never accept; the instance is already gone on its side.
                self._abandon_instance(
                    row["run_id"], row["challenge_id"],
                    reason=f"stop_retry_limit:{attempts}",
                )
                continue
            try:
                run = self.store.get_run(row["run_id"])
                self._stop_instance(
                    run,
                    {"id": row["challenge_id"], "external_id": row["external_id"]},
                )
            except Exception as exc:
                _recovery_logger.debug('Error handled in _retry_pending_instance_stops', exc_info=True)
                self.store.append_run_event(
                    row["run_id"], "instance.stop_retry_failed",
                    {"challenge_id": row["challenge_id"], "error": str(exc)},
                )

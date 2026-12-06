from __future__ import annotations

import json
import time
from concurrent.futures import TimeoutError as FuturesTimeoutError
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from psycopg.types.json import Jsonb

from backend.agent.jobs import AgentJobStore
from backend.blackboard import node_store
from backend.competition.services.support import (
    PARK_DIGEST_SYSTEM_PROMPT,
    _fallback_park_digest,
    _recovery_logger,
    _timestamp,
    writeups_enabled,
)
from backend.competition.store import CompetitionConflict
from backend.core.wp_writer import (
    WRITEUP_SYSTEM_PROMPT,
    generate_wp_content,
    persist_validated_writeup,
)
from backend.members.adapters import make_adapter


class CompetitionArtifactsMixin:
    """Run summaries, park handoffs, hint purchases and writeup jobs.

    Uses the facade-owned state and locks; do not instantiate separately.
    """

    def retry_wp(self, job_id: str) -> dict:
        with self.state.db.connect() as connection:
            row = connection.execute(
                """UPDATE competition_wp_jobs SET status='pending',next_attempt_at=now(),last_error=NULL
                   WHERE challenge_id=%s AND (status='deferred' OR (status='failed' AND attempts<5)) RETURNING *""",
                (job_id,),
            ).fetchone()
        if row is None:
            raise CompetitionConflict("WP job is not retryable")
        self.wake()
        return row

    def _maybe_buy_hint(self, run: dict, row: dict, attempts: int, platform) -> None:
        """Buy the platform hint once the challenge has been parked enough times.

        A hint discounts that challenge's remaining flags, so it is only worth
        buying for a target the run has already failed on more than once and
        still has window left to finish.
        """

        if not self.hint_at_attempt or attempts < self.hint_at_attempt:
            return
        metadata = row.get("metadata") or {}
        if metadata.get("hint_bought"):
            return
        remaining_minutes = self._remaining_minutes(run)
        if remaining_minutes is not None and remaining_minutes < self.hint_min_remaining_minutes:
            return
        external_id = str(row.get("external_id") or "")
        try:
            result = platform.hint(external_id)
        except Exception as exc:
            _recovery_logger.debug("Error handled in _maybe_buy_hint", exc_info=True)
            self.store.append_run_event(
                run["id"], "challenge.hint_failed",
                {"challenge_id": row["id"], "attempts": attempts, "error": str(exc)[:300]},
            )
            return
        hint = ""
        if isinstance(result, dict):
            hint = str(result.get("hint") or "").strip()
            if not hint and result.get("reason"):
                self.store.append_run_event(
                    run["id"], "challenge.hint_unavailable",
                    {"challenge_id": row["id"], "attempts": attempts, "reason": str(result["reason"])[:120]},
                )
                return
        if not hint:
            self.store.append_run_event(
                run["id"], "challenge.hint_empty",
                {"challenge_id": row["id"], "attempts": attempts},
            )
            return
        description = "【平台提示 · 扣分题】" + hint[:1600]
        project_id = row.get("project_id")
        with self.state.db.connect() as connection:
            if project_id:
                reserved = node_store.reserve_fact(connection, project_id, description)
                node_store.insert_fact(connection, project_id, reserved.id, description)
            connection.execute(
                """UPDATE competition_challenges
                   SET metadata = metadata || %s WHERE id=%s""",
                (Jsonb({"hint_bought": True, "hint_attempt": attempts, "hint_text": hint[:1600]}),
                 row["id"]),
            )
        self.store.append_run_event(
            run["id"], "challenge.hint_bought",
            {"challenge_id": row["id"], "attempts": attempts,
             "chars": len(hint), "remaining_minutes": remaining_minutes},
        )

    def _remaining_minutes(self, run: dict) -> float | None:
        ends_at = self._run_ends_at(run)
        if ends_at is None:
            return None
        return (ends_at - datetime.now(timezone.utc)).total_seconds() / 60.0

    @staticmethod
    def _p95(values: list[int]) -> int | None:
        if not values:
            return None
        ordered = sorted(int(value) for value in values)
        index = min(len(ordered) - 1, round(0.95 * (len(ordered) - 1)))
        return ordered[index]

    def _run_summary(self, run: dict) -> dict:
        """Operator-facing scorecard: window, slots, challenges and model.

        The four groups come from the plan's acceptance criteria so a run can
        be audited without reading the event stream.
        """

        spec = (run.get("config_snapshot") or {}).get("workflow_spec") or {}
        created = _timestamp(run.get("created_at"))
        now = datetime.now(timezone.utc)
        ends_at = self._run_ends_at(run)
        try:
            local_guard = float(spec.get("duration_minutes") or 0)
        except (TypeError, ValueError):
            local_guard = 0.0
        if spec.get("ends_at"):
            window_source = "competition"
        elif local_guard > 0:
            window_source = "local_guard"
        else:
            window_source = "unbounded"
        window = {
            "source": window_source,
            "minutes": (
                round((ends_at - created).total_seconds() / 60.0, 2)
                if ends_at is not None and created is not None else None
            ),
            "local_guard_minutes": local_guard,
        }
        rows = self.store.challenges(run["id"])
        total = len(rows)
        parked = 0
        solved = 0
        running = 0
        for row in rows:
            metadata = row.get("metadata") or {}
            try:
                attempts = int(metadata.get("attempts") or 0)
            except (TypeError, ValueError):
                attempts = 0
            parked += 1 if attempts > 0 else 0
            state = row.get("state")
            solved += 1 if state == "solved" else 0
            running += 1 if state == "solving" else 0
        attempted = 0
        resumed = 0
        turnover: list[int] = []
        assigned_seconds = 0.0
        with suppress(Exception), self.state.db.connect() as connection:
            row = connection.execute(
                """SELECT COUNT(DISTINCT challenge_id) AS attempted
                   FROM competition_assignments
                   WHERE run_id=%s AND role='primary'""",
                (run["id"],),
            ).fetchone()
            attempted = int((row or {}).get("attempted") or 0)
        with suppress(Exception), self.state.db.connect() as connection:
            row = connection.execute(
                """SELECT COUNT(*) AS resumed FROM competition_run_events
                   WHERE run_id=%s AND kind='session.resumed'""",
                (run["id"],),
            ).fetchone()
            resumed = int((row or {}).get("resumed") or 0)
        with suppress(Exception), self.state.db.connect() as connection:
            events = connection.execute(
                """SELECT (payload->>'ms')::int AS ms FROM competition_run_events
                   WHERE run_id=%s AND kind='slot.turnover_ms'
                   ORDER BY event_id DESC LIMIT 200""",
                (run["id"],),
            ).fetchall()
            turnover = [
                int(item["ms"]) for item in events if item.get("ms") is not None
            ]
        with suppress(Exception), self.state.db.connect() as connection:
            row = connection.execute(
                """SELECT COALESCE(SUM(EXTRACT(EPOCH FROM (
                       COALESCE(a.released_at, now()) - a.created_at))),0) AS seconds
                   FROM competition_assignments a
                   JOIN competition_challenges c ON c.id=a.challenge_id
                   WHERE a.run_id=%s AND a.role='primary'
                     AND c.metadata->>'remote'='true'""",
                (run["id"],),
            ).fetchone()
            assigned_seconds = float((row or {}).get("seconds") or 0)
        slot_limit = 0
        with suppress(Exception):
            slot_limit = int(self._remote_instance_limit(run, self._platform_for_run(run)) or 0)
        elapsed = max(1.0, (now - created).total_seconds()) if created else 1.0
        utilization = (
            min(1.0, assigned_seconds / (slot_limit * elapsed)) if slot_limit else 0.0
        )
        config = getattr(self.state, "config", None)
        member = getattr(config, "member", None)
        backup = getattr(config, "member_backup", None)
        key_slot = "primary"
        if backup is not None and getattr(backup, "configured", False):
            key_slot = "primary+backup (5/5)"
        # Finish metrics (plan V): how the run drained and whether anything
        # kept writing after the terminal event. Both are read from the durable
        # event stream so a restarted worker reports the same numbers.
        post_finish_events = 0
        drain_summary: dict[str, Any] | None = None
        stop_idempotent = 0
        with suppress(Exception), self.state.db.connect() as connection:
            row = connection.execute(
                """SELECT
                     (SELECT count(*) FROM competition_run_events
                       WHERE run_id=%s AND event_id > COALESCE(
                         (SELECT min(event_id) FROM competition_run_events
                           WHERE run_id=%s AND kind='run.finished'),
                         9223372036854775807)) AS post_finish_events,
                     (SELECT payload FROM competition_run_events
                       WHERE run_id=%s AND kind='run.drain_summary'
                       ORDER BY event_id DESC LIMIT 1) AS drain_summary,
                     (SELECT count(*) FROM competition_run_events
                       WHERE run_id=%s AND kind='instance.stop_idempotent'
                     ) AS stop_idempotent""",
                (run.get("id"), run.get("id"), run.get("id"), run.get("id")),
            ).fetchone()
            post_finish_events = int((row or {}).get("post_finish_events") or 0)
            drain_summary = (row or {}).get("drain_summary")
            stop_idempotent = int((row or {}).get("stop_idempotent") or 0)
        return {
            "run_id": run.get("id"),
            **self.store.plan_metrics(run["id"]),
            "status": run.get("status"),
            "generated_at": now.isoformat(),
            "window": window,
            "slots": {
                "limit": slot_limit,
                "utilization": round(utilization, 4),
                "turnover_p95_ms": self._p95(turnover),
                "turnover_samples": len(turnover),
            },
            "challenges": {
                "total": total,
                "attempted": attempted,
                "solved": solved,
                "running": running,
                "parked": parked,
                "resumed": resumed,
            },
            "model": {
                "id": getattr(member, "model", ""),
                "surface": getattr(member, "api_surface", "auto"),
                "key_slot": key_slot,
            },
            "drain_summary": drain_summary,
            "post_finish_events": post_finish_events,
            "instances": {"stop_idempotent": stop_idempotent},
        }

    def _write_run_summary(self, run: dict, *, emit_event: bool = True) -> None:
        """Persist summary.json next to the exports so the run is auditable.

        ``emit_event=False`` is used by drain-then-finish: the file must exist
        before ``run.finished`` while no event may land after it.
        """

        try:
            summary = self._run_summary(run)
            root = Path(
                getattr(self.state, "artifact_root", "data/artifacts")
            ) / "exports" / "competition"
            root.mkdir(parents=True, exist_ok=True)
            path = root / f"{run.get('id')}-summary.json"
            path.write_text(
                json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8",
            )
            if emit_event:
                self.store.append_run_event(
                    run["id"], "run.summary", {"path": str(path), **self.store.plan_metrics(run["id"])},
                )
        except Exception:
            _recovery_logger.debug("Error handled in _write_run_summary", exc_info=True)

    def _queue_park_digest(self, run: dict, row: dict, attempts: int, backoff: int) -> bool:
        """Consolidate the parked attempt before the challenge is ready again.

        The wait is bounded (park_digest_timeout, 90 seconds by default). A slow
        or failing model is replaced by the deterministic template, so parking
        releases the slot on time while still leaving a handoff in facts.
        """

        if not self.park_digests_enabled or not row.get("project_id"):
            return False
        challenge_id = row["id"]
        if challenge_id in self._digest_futures:
            return False
        deadline = time.monotonic() + self.park_digest_timeout
        try:
            future = self._digest_pool.submit(
                self._run_park_digest, run, dict(row), attempts, backoff, deadline,
            )
        except RuntimeError:
            return self._write_park_fallback(
                run, dict(row), attempts, backoff, reason="pool_closed",
            )
        self._digest_futures[challenge_id] = future
        try:
            ready = bool(future.result(timeout=self.park_digest_timeout))
        except FuturesTimeoutError:
            self.store.append_run_event(
                run["id"], "challenge.summary_timeout",
                {"challenge_id": challenge_id, "attempts": attempts,
                 "timeout_seconds": self.park_digest_timeout},
            )
            return self._write_park_fallback(
                run, dict(row), attempts, backoff, reason="timeout",
            )
        except Exception as exc:
            _recovery_logger.debug("Error handled in _queue_park_digest", exc_info=True)
            with suppress(Exception):
                self.store.append_run_event(
                    run["id"], "challenge.summary_failed",
                    {"challenge_id": challenge_id, "attempts": attempts,
                     "reason": "scheduler_exception", "error": str(exc)[:300]},
                )
            return self._write_park_fallback(
                run, dict(row), attempts, backoff, reason="exception",
            )
        finally:
            self._digest_futures.pop(challenge_id, None)
        if not ready:
            # The model path returned False: it either produced no body or ran
            # past its deadline. The handoff is the promise parking makes to the
            # next attempt, so the deterministic note is written instead of
            # leaving the challenge without one.
            return self._write_park_fallback(
                run, dict(row), attempts, backoff, reason="digest_not_written",
            )
        return True

    def _write_park_fallback(
        self, run: dict, row: dict, attempts: int, backoff: int, *, reason: str = ""
    ) -> bool:
        """Write the deterministic handoff, used when the model path does not."""

        events: list[dict] = []
        try:
            session_id = self._latest_session_id(run["id"], row["id"])
            if session_id:
                events = self.store.events(session_id, limit=120)
        except Exception:
            _recovery_logger.debug("Error handled in _write_park_fallback events", exc_info=True)
        digest = _fallback_park_digest(row, events, attempts, backoff)
        try:
            self._store_park_digest(
                run, row, attempts, digest, source="fallback", events=len(events),
            )
        except Exception as exc:
            _recovery_logger.debug("Error handled in _write_park_fallback write", exc_info=True)
            with suppress(Exception):
                self.store.append_run_event(
                    run["id"], "challenge.summary_failed",
                    {"challenge_id": row.get("id"), "attempts": attempts,
                     "reason": reason or "write_failed", "error": str(exc)[:300]},
                )
            return False
        with suppress(Exception):
            self.store.append_run_event(
                run["id"], "challenge.park_digest_fallback",
                {"challenge_id": row.get("id"), "attempts": attempts, "reason": reason},
            )
        return True

    def _store_park_digest(
        self, run: dict, row: dict, attempts: int, digest: str, *,
        source: str, events: int,
    ) -> None:
        challenge_id = row["id"]
        project_id = row.get("project_id")
        description = f"【park 交接 · 第 {attempts} 次】" + digest.strip()[:2900]
        with self.state.db.connect() as connection:
            reserved = node_store.reserve_fact(connection, project_id, description)
            node_store.insert_fact(connection, project_id, reserved.id, description)
            connection.execute(
                """UPDATE competition_challenges
                   SET metadata = metadata || %s WHERE id=%s""",
                (Jsonb({
                    "park_digest": digest.strip()[:2400],
                    "park_digest_attempt": attempts,
                }), challenge_id),
            )
        self.store.append_run_event(
            run["id"], "challenge.park_digest",
            {"challenge_id": challenge_id, "attempts": attempts,
             "chars": len(description), "events": events,
             "source": source},
        )

    def _run_park_digest(
        self, run: dict, row: dict, attempts: int, backoff: int,
        deadline: float | None = None,
    ) -> bool:
        challenge_id = row["id"]
        project_id = row.get("project_id")
        try:
            session_id = self._latest_session_id(run["id"], challenge_id)
            if session_id:
                with suppress(Exception):
                    AgentJobStore(self.state.db).mark_lost_for_session(session_id)
            events = self.store.events(session_id, limit=400) if session_id else []
            job_lines = self._park_job_lines(project_id)
            digest = ""
            source = "fallback"
            if events:
                digest = self._ask_for_park_digest(row, events, attempts, backoff)
                if digest:
                    source = "model"
                else:
                    with suppress(Exception):
                        self.store.append_run_event(
                            run["id"], "challenge.summary_empty",
                            {"challenge_id": challenge_id, "attempts": attempts,
                             "response": getattr(self, "_last_digest_meta", None) or {}},
                        )
            if not digest:
                digest = _fallback_park_digest(row, events, attempts, backoff)
            if job_lines:
                digest = digest.rstrip() + chr(10) + chr(10) + job_lines
            if deadline is not None and time.monotonic() > deadline:
                with suppress(Exception):
                    self.store.append_run_event(
                        run["id"], "challenge.summary_late",
                        {"challenge_id": challenge_id, "attempts": attempts,
                         "source": source},
                    )
                return False
            self._store_park_digest(
                run, row, attempts, digest, source=source, events=len(events),
            )
            return True
        except Exception as exc:
            _recovery_logger.debug("Error handled in _run_park_digest", exc_info=True)
            with suppress(Exception):
                self.store.append_run_event(
                    run["id"], "challenge.summary_failed",
                    {"challenge_id": challenge_id, "attempts": attempts,
                     "error": str(exc)[:300]},
                )
            return False

    def _park_job_lines(self, project_id: str) -> str:
        """One line per finished background job, straight from the job table.

        The Sugilite curator is the designed summarizer, but it is off for
        pentest projects and its digest only surfaces on the next context build.
        Parking is the one moment where the attempt's jobs are certainly over,
        so the handoff carries their outcome itself.
        """

        try:
            with self.state.db.connect() as connection:
                rows = connection.execute(
                    """SELECT command,state,exit_code,digest_json FROM agent_jobs
                       WHERE project_id=%s AND state IN ('exited','lost','cancelled')
                       ORDER BY finished_at DESC NULLS LAST LIMIT 6""",
                    (project_id,),
                ).fetchall()
        except Exception:  # noqa: BLE001 - a missing job table must not fail a park
            return ""
        if not rows:
            return ""
        lines = ["【后台作业结果（容器已销毁）】"]
        for row in rows:
            command = " ".join(str(row.get("command") or "").split())[:110]
            state = str(row.get("state") or "?")
            code = row.get("exit_code")
            digest = row.get("digest_json") or {}
            tail = ""
            if isinstance(digest, dict):
                tail = str(digest.get("summary") or "").strip().replace(chr(10), " ")[:100]
            suffix = "" if code is None else " " + str(code)
            lines.append(
                "- [" + state + suffix + "] " + command + ((" => " + tail) if tail else "")
            )
        return chr(10).join(lines)

    def _latest_session_id(self, run_id: str, challenge_id: str) -> str:
        with self.state.db.connect() as connection:
            row = connection.execute(
                """SELECT id FROM competition_sessions
                   WHERE run_id=%s AND challenge_id=%s
                   ORDER BY created_at DESC LIMIT 1""",
                (run_id, challenge_id),
            ).fetchone()
        return str(row["id"]) if row else ""

    def _ask_for_park_digest(self, row: dict, events: list[dict], attempts: int, backoff: int) -> str:
        config = getattr(self.state.config, "member", None)
        if config is None or not config.configured or config.api_format == "mock":
            return ""
        nl = chr(10)
        transcript = json.dumps(events, ensure_ascii=False)[:40_000]
        prompt = (
            "This attempt on one challenge ended early, so its container was closed. "
            + "It will be retried in about " + str(int(backoff)) + " minutes as attempt "
            + str(int(attempts)) + ", possibly by a different Member that sees only your note. "
            + "Write a compact handoff in Simplified Chinese, at most 260 words, with exactly five sections: "
            + "1) 已确认事实 (exact paths/commands/hashes), 2) 已排除方向 (hypothesis + why it failed), "
            + "3) 最后 3 条命令与输出要点, 4) 容器地址与端口 (services, ports, credentials, files), "
            + "5) 下一步建议 (2-3 concrete commands). "
            + "Never invent a flag or a fact outside the transcript. Never write 'keep exploring'; "
            + "every next step must be a command a fresh container can run."
            + nl + "Challenge: " + str(row.get("external_id")) + " attempt " + str(int(attempts))
            + nl + "Persisted session events:" + nl + transcript
            + nl + "可迁移战术（仅供选择方向，不是操作步骤）："
            + "；".join(item.get("direction", item["tactic"]) for item in self._recall_tactics(row))
        )
        adapter = make_adapter(config, name="park-digest")

        def _call(budget: int) -> str:
            return str(adapter.chat(
                [{"role": "user", "content": prompt}],
                system_prompt=PARK_DIGEST_SYSTEM_PROMPT,
                temperature=0.1,
                max_tokens=budget,
            ) or "").strip()

        text = _call(2048)
        meta = dict(getattr(adapter, "_last_response_meta", None) or {})
        if not text and meta.get("reasoning_present"):
            # A reasoning model can spend the whole budget thinking and return
            # an empty body. One retry with room for both halves is enough; the
            # park call is already bounded by park_digest_timeout, and the
            # caller writes the deterministic note if this still yields nothing.
            text = _call(4096)
            meta = dict(getattr(adapter, "_last_response_meta", None) or meta)
        self._last_digest_meta = meta
        return text

    def writeups_active(self) -> bool:
        """Hot switch: the WP page toggles writeups without restarting IPC.

        IPC_WP_JOBS=0 still disables WP for a scored benchmark at deploy time;
        the runtime config value is read on every dispatch, so enabling or
        disabling WP in the web UI applies to the very next challenge.
        """

        if not bool(getattr(self.state.config, "wp_enabled", True)):
            return False
        return writeups_enabled()

    def _dispatch_wp(self, run: dict) -> None:
        if not self.writeups_active():
            return
        finished = [key for key, future in self._wp_futures.items() if future.done()]
        for key in finished:
            self._wp_futures.pop(key, None)
        while len(self._wp_futures) < 2:
            claimed = self.store.claim_wp_job(run["id"], self.owner, require_verified=True)
            if claimed is None:
                return
            challenge_id = claimed["job"]["challenge_id"]
            self._wp_futures[challenge_id] = self._wp_pool.submit(
                self._run_wp_job, claimed
            )
            self.store.append_run_event(
                run["id"], "wp.started",
                {"challenge_id": challenge_id, "member": claimed["job"]["member"]},
            )

    def _run_wp_job(self, claimed: dict) -> None:
        job, assignment = claimed["job"], claimed["assignment"]
        challenge = next(
            item for item in self.store.challenges(job["run_id"])
            if item["id"] == job["challenge_id"]
        )
        project_id = challenge.get("project_id")
        if not project_id:
            self.store.finish_wp_job(assignment, error="challenge has no project workspace")
            return
        try:
            config = self.state.config.member
            generator = None
            if config is not None and config.configured and config.api_format != "mock":
                adapter = make_adapter(config, name=job["member"])
                session_events = self.store.events(job["session_id"], limit=500)
                session_context = json.dumps(session_events, ensure_ascii=False)[:40_000]

                def generator(prompt: str) -> str:
                    return adapter.chat(
                        [{"role": "user", "content": (
                            "Continue the original challenge session by producing its final writeup.\n"
                            f"Persisted session events:\n{session_context}\n\n{prompt}"
                        )}],
                        system_prompt=WRITEUP_SYSTEM_PROMPT,
                        temperature=0.1,
                        max_tokens=8192,
                    )

            evidence_logs = {
                kind: self.state.logger.read_log(kind, project_id, limit=160)
                for kind in ("project", "tool", "llm", "memory")
            }
            content, expected_flag = generate_wp_content(
                self.state.db, project_id, generator=generator,
                evidence_logs=evidence_logs,
            )
            with self.state.db.connect() as connection:
                path, _rollback = persist_validated_writeup(
                    connection, project_id, self.state.wp_dir, content,
                    expected_flag=expected_flag,
                )
            self.store.finish_wp_job(assignment, artifact_path=path)
            self.store.append_run_event(
                job["run_id"], "wp.completed",
                {"challenge_id": job["challenge_id"], "member": job["member"],
                 "artifact_path": path},
            )
        except Exception as exc:
            _recovery_logger.debug('Error handled in _run_wp_job', exc_info=True)
            finished_job = None
            with suppress(CompetitionConflict):
                finished_job = self.store.finish_wp_job(assignment, error=str(exc))
            self.store.append_run_event(
                job["run_id"], "wp.failed" if finished_job and finished_job.get("status") == "failed" else "wp.deferred",
                {"challenge_id": job["challenge_id"], "member": job["member"],
                 "error": str(exc)},
            )

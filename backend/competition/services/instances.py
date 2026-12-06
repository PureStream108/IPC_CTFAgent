from __future__ import annotations

import hashlib
import json
import time
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from typing import Any

from psycopg.types.json import Jsonb

from backend.competition.policy import phase_for, plan_assignments
from backend.competition.services.support import (
    _recovery_logger,
    _timestamp,
)
from backend.competition.store import SERVICE_MEMBER_ID
from backend.competition.transport import Envelope


class InstanceAllocationMixin:
    """Instance admission, preparation, renewal and published endpoints.

    Uses the facade-owned state and locks; do not instantiate separately.
    """

    def _prestart_lookahead(self, run: dict) -> None:
        """Warm the next remote container while the current slot is closing.

        The platform API is not the bottleneck (launch p90 was 4s); the wasted
        time is the gap between closing a slot and the next assignment starting
        its container. Two lookahead workers open the next instance early,
        without assigning it, and only while the platform quota has room.
        """

        orchestrator = getattr(self.state, "orchestrator", None)
        stop_event = getattr(self, "_stop", None)
        if orchestrator is None or (stop_event is not None and stop_event.is_set()):
            return
        if run.get("status") not in {None, "running"}:
            return
        platform = self._platform_for_run(run)
        if not self._supports_instance_lifecycle(platform):
            return
        for key, future in list(self._prestart_futures.items()):
            if future.done():
                self._prestart_futures.pop(key, None)
        rows = self.store.challenges(run["id"])
        active = self.store.assignments(run["id"], active_only=True)
        challenges = self._policy_challenges(rows, active)
        remote = [
            challenge for challenge in challenges
            if challenge.remote and challenge.state in {"ready", "solving"}
            and (challenge.retry_at is None or challenge.retry_at <= datetime.now(timezone.utc))
        ]
        if not remote:
            return
        remote_limit = self._remote_instance_limit(run, platform)
        remote_used = sum(bool(item.members) and item.remote for item in challenges)
        with suppress(Exception):
            with self.state.db.connect() as connection:
                row = connection.execute(
                    """SELECT COUNT(*) AS active FROM competition_instances i
                       WHERE i.run_id=%s
                         AND i.state IN ('ready','running','active','start_pending','stop_pending')
                         AND NOT EXISTS (
                           SELECT 1 FROM competition_assignments a
                           WHERE a.challenge_id=i.challenge_id AND a.released_at IS NULL)""",
                    (run["id"],),
                ).fetchone()
            remote_used += int((row or {}).get("active") or 0)
        free = max(0, remote_limit - remote_used)
        if free <= 0:
            return
        now = datetime.now(timezone.utc)
        ends_at = self._run_ends_at(run)
        started_at = _timestamp(run.get("created_at"))
        plans = plan_assignments(
            remote,
            occupied_members={item["member"] for item in active},
            remote_capacity=free,
            now=now,
            local_capacity=0,
            available_members={member.name for member in self.state.config.available_members()},
            phase=phase_for(now, started_at, ends_at),
            remaining_seconds=(ends_at - now).total_seconds() if ends_at else None,
            **self._scheduler_options(),
        )
        by_id = {item["id"]: item for item in rows}
        blocked: set[str] = set()
        with suppress(Exception), self.state.db.connect() as connection:
            pending_rows = connection.execute(
                """SELECT challenge_id,state,metadata FROM competition_instances
                   WHERE run_id=%s AND state IN ('expired','start_pending','stop_pending')""",
                (run["id"],),
            ).fetchall()
        for item in pending_rows:
            if item["state"] == "expired":
                repair = _timestamp((item.get("metadata") or {}).get("repair_after"))
                if repair is None or repair > now:
                    blocked.add(item["challenge_id"])
            else:
                blocked.add(item["challenge_id"])
        scheduled = 0
        for plan in plans:
            if not plan.needs_instance or scheduled >= 2:
                continue
            if plan.challenge_id in blocked:
                continue
            key = (run["id"], plan.challenge_id)
            if key in self._prestart_futures:
                continue
            if self._instance_ready(plan.challenge_id):
                continue
            row = by_id.get(plan.challenge_id)
            if row is None:
                continue
            try:
                self._prestart_futures[key] = self._prestart_pool.submit(
                    self._start_instance, run, row
                )
            except RuntimeError:
                return
            scheduled += 1
            self.store.append_run_event(
                run["id"], "instance.prestart",
                {"challenge_id": plan.challenge_id, "member": plan.member},
            )

    @staticmethod
    def _resolve_remote_limit(configured_spec: dict, platform: Any, run_limits=None) -> tuple[int, str]:
        """Share the same precedence between preflight, run snapshots and ticks."""
        run_limits = run_limits or {}
        if isinstance(run_limits, str):
            try:
                run_limits = json.loads(run_limits)
            except (TypeError, ValueError):
                run_limits = {}
        override = run_limits.get("remote_concurrency") if isinstance(run_limits, dict) else None
        configured = override if override is not None else configured_spec.get("remote_concurrency", 0)
        if override is not None or configured:
            return max(0, int(configured)), "run" if override is not None else "workflow.remote_concurrency"
        reported = None
        reader = getattr(platform, "instance_limit", None)
        if callable(reader):
            try:
                reported = reader()
            except Exception:
                _recovery_logger.debug('Error handled in _resolve_remote_limit', exc_info=True)
                reported = None
        if reported is not None:
            return max(0, int(reported)), "platform.reported"
        if configured_spec.get("remote_instance_limit"):
            return int(configured_spec["remote_instance_limit"]), "workflow.remote_instance_limit"
        return (1, "platform.default") if InstanceAllocationMixin._supports_instance_lifecycle(platform) else (0, "platform.unsupported")

    def _remote_instance_limit(self, run: dict, platform: Any) -> int:
        limit, source = self._resolve_remote_limit(run["config_snapshot"]["workflow_spec"], platform, run.get("limits"))
        if source != "platform.default":
            return limit
        warning_key = (run["id"], "instance_limit_default")
        if warning_key not in self._instance_capability_warnings:
            self._instance_capability_warnings.add(warning_key)
            self.store.append_run_event(
                run["id"], "instance.limit_defaulted",
                {
                    "limit": 1,
                    "reason": "platform reported no per-team container limit and "
                              "the workflow sets no remote_instance_limit",
                },
            )
        return limit

    def _local_task_limit(self, run: dict) -> int:
        """Read the mutable local capacity on every scheduler tick."""
        limits = run.get("limits") or {}
        if isinstance(limits, str):
            try:
                limits = json.loads(limits)
            except (TypeError, ValueError):
                limits = {}
        value = limits.get("max_concurrent_tasks") if isinstance(limits, dict) else None
        if value is None:
            value = self.state.config.limits.max_concurrent_tasks
        try:
            return max(0, int(value))
        except (TypeError, ValueError):
            return max(0, int(self.state.config.limits.max_concurrent_tasks))

    def _instance_ready(self, challenge_id: str) -> bool:
        with self.state.db.connect() as connection:
            row = connection.execute(
                "SELECT state FROM competition_instances WHERE challenge_id=%s",
                (challenge_id,),
            ).fetchone()
        return bool(row and row["state"] == "ready")

    @staticmethod
    def _supports_instance_lifecycle(platform: Any) -> bool:
        """Return whether this adapter can own a remote instance safely.

        ``CompetitionPlatform`` publishes an explicit capability, while the
        deterministic fixture and older adapters only expose methods.  A
        capability is considered usable only when a real start method exists;
        treating a read-only ``instances()`` endpoint as writable would reserve
        a seat forever and repeatedly retry a side effect that cannot succeed.
        """
        declared = getattr(platform, "supports_instances", None)
        if declared is False:
            return False
        return callable(getattr(platform, "start_instance", None))

    @staticmethod
    def _instance_next_renewal(value: Any, *, default_seconds: int = 300) -> datetime:
        """Calculate a bounded renewal point from a platform response."""
        now = datetime.now(timezone.utc)
        if isinstance(value, dict):
            for key in ("renew_after", "renewAfter", "ttl_seconds", "ttlSeconds"):
                raw = value.get(key)
                try:
                    seconds = max(5, min(3600, int(float(raw))))
                except (TypeError, ValueError):
                    continue
                return now + timedelta(seconds=seconds)
            for key in ("expires_at", "expiresAt", "expiration", "expireAt"):
                raw = value.get(key)
                if raw:
                    try:
                        expiry = _timestamp(raw)
                    except (TypeError, ValueError):
                        expiry = None
                    if expiry is not None:
                        remaining = max(5, int((expiry - now).total_seconds()))
                        margin = value.get("renew_before_seconds")
                        if isinstance(margin, (int, float)) and margin > 0:
                            return now + timedelta(seconds=max(5, remaining - margin))
                        return now + timedelta(
                            seconds=max(5, min(3600, remaining // 2))
                        )
        return now + timedelta(seconds=default_seconds)

    def _publish_instance_entries(self, run: dict) -> None:
        """Push each live instance entry to its seated Members over recon.

        The project facts only carry the platform list URL, so without this a
        container challenge leaves the Member guessing its target — observed
        behaviour was Members probing the platform host itself.  Entries change
        on every rebuild, so the notice is republished whenever the stored
        entry differs from what this session last heard.
        """
        with self.state.db.connect() as connection:
            instances = connection.execute(
                """SELECT i.challenge_id,i.external_id,i.metadata,c.instance_generation
                   FROM competition_instances i JOIN competition_challenges c ON c.id=i.challenge_id
                   WHERE i.run_id=%s AND i.state IN ('ready','running','active')""",
                (run["id"],),
            ).fetchall()
        if not instances:
            return
        now = datetime.now(timezone.utc)
        for instance in instances:
            metadata = instance.get("metadata") or {}
            entry = metadata.get("entry") or metadata.get("url")
            if not entry:
                continue
            for assignment in self.store.assignments(run["id"], active_only=True):
                if assignment["challenge_id"] != instance["challenge_id"]:
                    continue
                if assignment["role"] == "wp":
                    continue
                generation = int(instance["instance_generation"])
                key = (instance["challenge_id"], assignment["session_id"], str(entry), generation)
                if key in self._published_instance_entries:
                    continue
                message = Envelope(
                    run_id=run["id"],
                    challenge_id=instance["challenge_id"],
                    sender_member_id=SERVICE_MEMBER_ID,
                    receiver_member_id=assignment["member"],
                    sender_session_id=assignment["session_id"],
                    receiver_session_id=assignment["session_id"],
                    request_id=(
                        f"target-instance:{instance['challenge_id']}:{assignment['session_id']}"
                        f":g{generation}:e{int(assignment['epoch'])}:"
                        f"{hashlib.sha256(str(entry).encode()).hexdigest()[:12]}"
                    ),
                    correlation_id=f"target-instance:{instance['challenge_id']}",
                    lease_epoch=int(assignment["epoch"]),
                    created_at=now,
                    deadline_at=now + timedelta(hours=6),
                    message_type="recon",
                    payload={
                        "kind": "target_instance",
                        "external_id": instance["external_id"],
                        "entry": str(entry),
                        "instance_generation": generation,
                        "instruction": (
                            "This challenge's live target is the per-team instance at this entry. "
                            "Attack only this address. Never probe, scan, or submit to the "
                            "competition platform itself."
                        ),
                    },
                )
                try:
                    self.publish_recon(message)
                    self._published_instance_entries.add(key)
                except Exception as exc:
                    _recovery_logger.debug('Error handled in _publish_instance_entries', exc_info=True)
                    self.store.append_run_event(
                        run["id"], "instance.entry_publish_failed",
                        {"challenge_id": instance["challenge_id"], "error": str(exc)},
                    )

    def _repair_assigned_instances(self, run: dict) -> None:
        """Repair an expired target that still belongs to an admitted solver."""
        assigned = {row["challenge_id"] for row in self.store.assignments(run["id"], active_only=True) if row["role"] != "wp"}
        with self.state.db.connect() as connection:
            expired = {row["challenge_id"] for row in connection.execute(
                """SELECT challenge_id FROM competition_instances WHERE run_id=%s AND state='expired'
                   AND metadata->>'repair_required'='true'""", (run["id"],),
            ).fetchall()}
        for challenge in self.store.challenges(run["id"]):
            if (
                challenge["id"] in assigned & expired
                and challenge["state"] == "solving"
                and self._start_instance(run, challenge)
            ):
                self.store.append_run_event(run["id"], "instance.repaired", {"challenge_id": challenge["id"]})

    def _renew_instances(self, run: dict) -> None:
        platform = self._platform_for_run(run)
        with self.state.db.connect() as connection:
            due = connection.execute(
                """SELECT * FROM competition_instances
                   WHERE run_id=%s AND owned=true AND state='ready'
                   AND next_renew_at IS NOT NULL AND next_renew_at<=now()""",
                (run["id"],),
            ).fetchall()
        for instance in due:
            self.store.append_run_event(run["id"], "instance.renew_requested", {"challenge_id": instance["challenge_id"]})
            try:
                renewed = platform.renew_instance(instance["external_id"])
            except Exception as exc:
                _recovery_logger.debug('Error handled in _renew_instances', exc_info=True)
                message = str(exc).casefold()
                reason = getattr(exc, "reason", "")
                if reason in {"expired", "missing"} or (not reason and any(
                    token in message for token in ("not created", "does not exist", "expired", "not found")
                )):
                    with self.state.db.connect() as connection:
                        connection.execute(
                            """UPDATE competition_instances SET state='expired',next_renew_at=NULL,
                               metadata=metadata || %s,updated_at=now() WHERE challenge_id=%s""",
                            (Jsonb({"renew_error": str(exc), "repair_required": True,
                                    "repair_after": (datetime.now(timezone.utc) + timedelta(seconds=60)).isoformat()}), instance["challenge_id"]),
                        )
                    self.store.append_run_event(
                        run["id"], "instance.expired",
                        {"challenge_id": instance["challenge_id"], "reason": reason or "unavailable",
                         "renew_error": str(exc), "external_id": instance["external_id"]},
                    )
                    continue
                try:
                    retry_after = max(5, min(3600, int(getattr(exc, "retry_after", 60))))
                except (TypeError, ValueError):
                    retry_after = 60
                with self.state.db.connect() as connection:
                    connection.execute(
                        """UPDATE competition_instances SET next_renew_at=now()+(%s*interval '1 second'),
                           metadata=metadata || %s,updated_at=now() WHERE challenge_id=%s""",
                        (retry_after, Jsonb({"renew_error": str(exc), "renew_error_kind": reason or "transient"}),
                         instance["challenge_id"]),
                    )
                self.store.append_run_event(
                    run["id"], "instance.renew_failed",
                    {"challenge_id": instance["challenge_id"], "external_id": instance["external_id"],
                     "error": str(exc), "reason": reason or "transient", "retry_after": retry_after},
                )
                continue
            next_renewal = self._instance_next_renewal(renewed)
            with self.state.db.connect() as connection:
                if isinstance(renewed, dict):
                    connection.execute(
                        """UPDATE competition_instances SET metadata=%s,
                           next_renew_at=%s,updated_at=now() WHERE challenge_id=%s""",
                        (Jsonb(renewed), next_renewal, instance["challenge_id"]),
                    )
                else:
                    connection.execute(
                        """UPDATE competition_instances SET next_renew_at=%s,
                           updated_at=now() WHERE challenge_id=%s""",
                        (next_renewal, instance["challenge_id"]),
                    )
            self.store.append_run_event(run["id"], "instance.renewed", {"challenge_id": instance["challenge_id"]})

    def _instance_slot_available(self, run: dict, challenge: dict, platform) -> bool:
        """Re-check the platform quota immediately before starting a container.

        Lookahead and the tick planner compute capacity independently. Between
        planning and the platform call another start can land, and TSecBench
        answers 409 "max active"; checking here turns that race into a cheap
        deferral instead of a failed start.
        """

        with suppress(Exception):
            limit = int(self._remote_instance_limit(run, platform) or 0)
            if limit <= 0:
                return True
            with self.state.db.connect() as connection:
                row = connection.execute(
                    """SELECT COUNT(DISTINCT i.challenge_id) AS used
                       FROM competition_instances i
                       JOIN competition_run_challenges rc ON rc.challenge_id=i.challenge_id
                       WHERE rc.run_id=%s
                         AND i.state IN ('ready','running','active','start_pending','stop_pending')""",
                    (run["id"],),
                ).fetchone()
            return int((row or {}).get("used") or 0) < limit
        return True

    def _try_reuse_instance(
        self, run: dict, challenge: dict, platform, existing: dict
    ) -> bool:
        """Renew a parked container before paying for a fresh one.

        A parked challenge keeps its competition_instances row on purpose. When
        the platform still owns the container, renewing it saves the cold start;
        when renewal fails because the box is gone, the caller falls through to
        the normal start/rebuild path.
        """

        renew = getattr(platform, "renew_instance", None)
        if not callable(renew):
            return False
        started = time.monotonic()
        try:
            result = renew(challenge["external_id"])
        except Exception:
            _recovery_logger.debug("instance renew failed; falling back to start", exc_info=True)
            return False
        if not isinstance(result, dict):
            return False
        state = str(result.get("state", "ready")).strip().lower()
        if state not in {"ready", "running", "active"}:
            return False
        result.setdefault("state", "ready")
        next_renewal = self._instance_next_renewal(result)
        try:
            with self.state.db.connect() as connection:
                connection.execute(
                    """UPDATE competition_instances
                       SET state='ready',
                           metadata = COALESCE(metadata,'{}'::jsonb) || %s,
                           next_renew_at=%s, updated_at=now()
                       WHERE challenge_id=%s""",
                    (Jsonb({**result, "reused": True}), next_renewal, challenge["id"]),
                )
        except Exception:
            _recovery_logger.debug("instance reuse registration failed", exc_info=True)
            return False
        self.store.append_run_event(
            run["id"], "instance.reused",
            {"challenge_id": challenge["id"],
             "reuse_ms": int((time.monotonic() - started) * 1000),
             "previous_state": existing.get("state")},
        )
        return True

    def _start_instance(self, run: dict, challenge: dict) -> bool:
        platform = self._platform_for_run(run)
        if not self._supports_instance_lifecycle(platform):
            return False
        with self.state.db.connect() as connection:
            existing = connection.execute(
                "SELECT state,metadata FROM competition_instances WHERE challenge_id=%s",
                (challenge["id"],),
            ).fetchone()
        if existing is not None and existing["state"] == "expired":
            repair_after = (existing.get("metadata") or {}).get("repair_after")
            if repair_after:
                try:
                    if _timestamp(repair_after) and _timestamp(repair_after) > datetime.now(timezone.utc):
                        return False
                except (TypeError, ValueError):
                    pass
        if existing is not None and existing["state"] in {
            "ready", "running", "active", "start_pending", "stop_pending"
        }:
            return existing["state"] in {"ready", "running", "active"}
        if not self._instance_slot_available(run, challenge, platform):
            self.store.append_run_event(
                run["id"], "instance.quota_deferred",
                {"challenge_id": challenge["id"],
                 "reason": "platform active-instance limit already occupied"},
            )
            return False
        if (
            existing is not None
            and existing["state"] == "stopped"
            and self._try_reuse_instance(run, challenge, platform, existing)
        ):
            return True
        started = time.monotonic()
        try:
            self.store.append_run_event(run["id"], "instance.start_requested", {"challenge_id": challenge["id"]})
            result = platform.start_instance(challenge["external_id"])
        except Exception as exc:
            _recovery_logger.debug('Error handled in _start_instance', exc_info=True)
            if self._is_platform_closed(exc):
                self._note_platform_closed(run["id"], exc)
            with self.state.db.connect() as connection:
                connection.execute(
                    """INSERT INTO competition_instances
                       (challenge_id,run_id,external_id,state,metadata,updated_at)
                       VALUES (%s,%s,%s,'expired',%s,now())
                       ON CONFLICT (challenge_id) DO UPDATE SET state='expired',
                         metadata=competition_instances.metadata || EXCLUDED.metadata,
                         updated_at=now()""",
                    (challenge["id"], run["id"], challenge["external_id"],
                     Jsonb({"start_error": str(exc), "repair_after": (datetime.now(timezone.utc) + timedelta(seconds=60)).isoformat()})),
                )
            self.store.append_run_event(
                run["id"], "instance.start_failed",
                {"challenge_id": challenge["id"], "error": str(exc)},
            )
            return False
        start_ms = int((time.monotonic() - started) * 1000)
        if not isinstance(result, dict):
            result = {"state": "ready"}
        state = str(result.get("state", "ready")).strip().lower()
        if state not in {"ready", "running", "active"}:
            with self.state.db.connect() as connection:
                connection.execute(
                    """INSERT INTO competition_instances
                       (challenge_id,run_id,external_id,state,metadata,updated_at)
                       VALUES (%s,%s,%s,'start_pending',%s,now())
                       ON CONFLICT (challenge_id) DO UPDATE SET state='start_pending',
                       metadata=EXCLUDED.metadata,updated_at=now()""",
                    (challenge["id"], run["id"], challenge["external_id"], Jsonb(result)),
                )
            self.store.append_run_event(
                run["id"], "instance.start_pending",
                {"challenge_id": challenge["id"], "state": state or "unknown",
                 "start_ms": start_ms},
            )
            return False
        result.setdefault("state", "ready")
        next_renewal = self._instance_next_renewal(result)
        try:
            with self.state.db.connect() as connection:
                connection.execute(
                    """INSERT INTO competition_instances
                       (challenge_id,run_id,external_id,state,metadata,next_renew_at)
                       VALUES (%s,%s,%s,'ready',%s,%s)
                       ON CONFLICT (challenge_id) DO UPDATE SET state='ready',metadata=EXCLUDED.metadata,
                       next_renew_at=EXCLUDED.next_renew_at,updated_at=now()""",
                    (
                        challenge["id"], run["id"], challenge["external_id"],
                        Jsonb(result), next_renewal,
                    ),
                )
                connection.execute(
                    "UPDATE competition_challenges SET instance_generation=instance_generation+1 WHERE id=%s",
                    (challenge["id"],),
                )
        except Exception as exc:
            _recovery_logger.debug('Error handled in _start_instance', exc_info=True)
            try:
                with self.state.db.connect() as connection:
                    connection.execute(
                        """INSERT INTO competition_instances
                           (challenge_id,run_id,external_id,state,metadata,updated_at)
                           VALUES (%s,%s,%s,'stop_pending',%s,now())
                           ON CONFLICT (challenge_id) DO UPDATE SET state='stop_pending',
                           metadata=EXCLUDED.metadata,updated_at=now()""",
                        (
                            challenge["id"], run["id"], challenge["external_id"],
                            Jsonb({"registration_error": str(exc)}),
                        ),
                    )
            finally:
                self.store.append_run_event(
                    run["id"], "instance.registration_failed",
                    {"challenge_id": challenge["id"], "error": str(exc)},
                )
            return False
        self.store.append_run_event(
            run["id"], "instance.started",
            {"challenge_id": challenge["id"], "start_ms": start_ms,
             "repair": bool(existing and existing["state"] == "expired")},
        )
        return True

from __future__ import annotations

import json

from psycopg.types.json import Jsonb

from backend.competition.repositories.support import (
    CompetitionConflict,
    _redact_snapshot,
    new_id,
)
from backend.core.config import MEMBER_NAMES
from backend.core.validation import InputValidationError


class RunRepositoryMixin:
    """Run controls, durable challenge identity and revision transitions.

    Uses the facade-owned state and locks; do not instantiate separately.
    """

    def queue_control(self, run_id: str, action: str, revision: int, operation_id: str | None = None) -> dict:
        if action not in {"pause", "resume", "stop", "refresh", "reset_exhausted"}:
            raise ValueError("unsupported run action")
        operation_id = operation_id or new_id()
        with self.db.connect() as connection:
            previous = connection.execute("SELECT * FROM competition_control_operations WHERE id=%s", (operation_id,)).fetchone()
            if previous:
                if (previous["run_id"], previous["action"], previous["requested_revision"]) != (run_id, action, revision):
                    raise CompetitionConflict("control operation id reused with different content")
                return previous
            run = connection.execute("SELECT revision FROM competition_runs WHERE id=%s", (run_id,)).fetchone()
            if run is None:
                raise KeyError(run_id)
            if run["revision"] != revision:
                raise CompetitionConflict("stale run revision")
            connection.execute(
                """INSERT INTO competition_control_operations(id,run_id,action,requested_revision)
                   VALUES (%s,%s,%s,%s) ON CONFLICT(id) DO NOTHING""", (operation_id, run_id, action, revision),
            )
            operation = connection.execute("SELECT * FROM competition_control_operations WHERE id=%s", (operation_id,)).fetchone()
            if (operation["run_id"], operation["action"], operation["requested_revision"]) != (run_id, action, revision):
                raise CompetitionConflict("control operation id reused with different content")
            return operation

    def claim_control(self, owner: str) -> dict | None:
        with self.db.connect() as connection:
            operation = connection.execute(
                """UPDATE competition_control_operations SET status='running',owner=%s,epoch=epoch+1,
                       lease_expires_at=now()+interval '90 seconds'
                   WHERE id=(SELECT o.id FROM competition_control_operations o JOIN competition_runs r ON r.id=o.run_id
                             WHERE (o.status='queued' OR (o.status='running' AND o.lease_expires_at<=now()))
                               AND (r.status IN ('stopped','finished') OR r.lease_owner=%s
                                    OR r.lease_expires_at IS NULL OR r.lease_expires_at<=now())
                             ORDER BY o.created_at,o.id FOR UPDATE OF o SKIP LOCKED LIMIT 1)
                   RETURNING *""", (owner, owner),
            ).fetchone()
            if operation:
                connection.execute(
                    """UPDATE competition_runs SET lease_owner=%s,lease_expires_at=now()+interval '90 seconds'
                       WHERE id=%s AND status NOT IN ('finished','stopped')""", (owner, operation["run_id"]),
                )
            return operation

    def finish_control(self, operation: dict, *, error: str | None = None) -> bool:
        with self.db.connect() as connection:
            return connection.execute(
                """UPDATE competition_control_operations SET status=%s,error=%s,finished_at=now(),lease_expires_at=NULL
                   WHERE id=%s AND owner=%s AND epoch=%s AND status='running' RETURNING id""",
                ("failed" if error else "completed", error, operation["id"], operation["owner"], operation["epoch"]),
            ).fetchone() is not None

    def control_operation(self, run_id: str, operation_id: str) -> dict:
        with self.db.connect() as connection:
            result = connection.execute(
                "SELECT * FROM competition_control_operations WHERE id=%s AND run_id=%s", (operation_id, run_id),
            ).fetchone()
        if result is None:
            raise KeyError(operation_id)
        return result

    def create_run(self, workflow_id: str, identity_key: str, idempotency_key: str, snapshot: dict) -> dict:
        if not identity_key.strip() or not idempotency_key.strip():
            raise ValueError("identity and idempotency keys are required")
        with self.db.connect() as connection:
            self._lock(connection, None)
            existing = connection.execute(
                "SELECT * FROM competition_runs WHERE idempotency_key = %s", (idempotency_key,),
            ).fetchone()
            if existing:
                if existing["workflow_id"] != workflow_id or existing["identity_key"] != identity_key:
                    raise CompetitionConflict("idempotency key belongs to another run request")
                return existing
            active = connection.execute(
                "SELECT id FROM competition_runs WHERE status NOT IN ('finished','stopped')",
            ).fetchone()
            if active:
                raise CompetitionConflict("another competition is active")
            limits = snapshot.get("limits") if isinstance(snapshot, dict) else None
            if not isinstance(limits, dict):
                limits = {}
            return connection.execute(
                """INSERT INTO competition_runs
                   (id,workflow_id,identity_key,idempotency_key,config_snapshot,limits)
                   VALUES (%s,%s,%s,%s,%s,%s) RETURNING *""",
                (new_id(), workflow_id, identity_key, idempotency_key, Jsonb(snapshot), Jsonb(limits)),
            ).fetchone()

    def run_by_idempotency(self, idempotency_key: str) -> dict | None:
        with self.db.connect() as connection:
            return connection.execute(
                "SELECT * FROM competition_runs WHERE idempotency_key=%s",
                (idempotency_key,),
            ).fetchone()

    def register_challenge(self, run_id: str, external_id: str, metadata: dict) -> dict:
        if not external_id.strip():
            raise ValueError("external id is required")
        with self.db.connect() as connection:
            self._lock(connection, run_id)
            run = connection.execute("SELECT * FROM competition_runs WHERE id=%s", (run_id,)).fetchone()
            if run is None:
                raise KeyError(run_id)
            existing = connection.execute(
                """SELECT c.* FROM competition_challenges c
                   JOIN competition_run_challenges rc ON rc.challenge_id=c.id
                   WHERE rc.run_id=%s AND c.external_id=%s FOR UPDATE""",
                (run_id, external_id),
            ).fetchone()
            if existing is not None:
                row = connection.execute(
                    """UPDATE competition_challenges
                          SET metadata=metadata || %s,
                              first_seen_at=COALESCE(first_seen_at, now())
                        WHERE id=%s RETURNING *""",
                    (Jsonb(metadata), existing["id"]),
                ).fetchone()
            else:
                row = connection.execute(
                    """INSERT INTO competition_challenges
                       (id,identity_key,external_id,run_id,metadata,first_seen_at)
                       VALUES (%s,%s,%s,%s,%s,now()) RETURNING *""",
                    (new_id(), run["identity_key"], external_id, run_id, Jsonb(metadata)),
                ).fetchone()
            connection.execute(
                """INSERT INTO competition_run_challenges (run_id,challenge_id)
                   VALUES (%s,%s) ON CONFLICT DO NOTHING""", (run_id, row["id"]),
            )
            return row

    def transition_run(
        self, run_id: str, status: str, *, revision: int,
        permit_active: bool = False,
    ) -> dict:
        allowed = {
            "preflight": {"importing", "blocked", "stopped"},
            "importing": {"running", "blocked", "paused", "stopped"},
            "running": {"paused", "blocked", "draining", "stopped"},
            "paused": {"running", "blocked", "stopped"},
            "blocked": {"preflight", "importing", "running", "paused", "stopped"},
            "draining": {"finished", "stopped"},
        }
        with self.db.connect() as connection:
            self._lock(connection, run_id)
            run = connection.execute("SELECT * FROM competition_runs WHERE id=%s FOR UPDATE", (run_id,)).fetchone()
            if not run:
                raise KeyError(run_id)
            if run["revision"] != revision or status not in allowed.get(run["status"], set()):
                raise CompetitionConflict("stale revision or invalid run transition")
            if status in {"finished", "stopped"} and not permit_active:
                active = connection.execute(
                    "SELECT 1 FROM competition_assignments WHERE run_id=%s AND released_at IS NULL", (run_id,),
                ).fetchone()
                if active:
                    raise CompetitionConflict("cancel and release all assignments before finishing the run")
            return connection.execute(
                """UPDATE competition_runs SET status=%s,revision=revision+1,updated_at=now()
                   WHERE id=%s RETURNING *""", (status, run_id),
            ).fetchone()

    def revive_run(self, run_id: str) -> dict:
        """Return a stopped/finished run to running without rewriting history.

        A local one-challenge run is the durable record of one Project: the
        operator may stop it and start the challenge again.  The run keeps its
        id, events and challenge rows, so nothing is duplicated.
        """

        with self.db.connect() as connection:
            self._lock(connection, run_id)
            row = connection.execute(
                """UPDATE competition_runs
                   SET status='running', revision=revision+1, updated_at=now()
                   WHERE id=%s AND status IN ('stopped','finished','paused','blocked')
                   RETURNING *""",
                (run_id,),
            ).fetchone()
            if row is None:
                raise CompetitionConflict("run cannot be revived")
            connection.execute(
                """UPDATE competition_challenges SET state='ready'
                   WHERE run_id=%s AND state IN ('stopped','expired','blocked','failed')""",
                (run_id,),
            )
            return row

    def mark_ready(self, challenge_id: str) -> bool:
        """Call only after attachments and required instance are prepared."""
        with self.db.connect() as connection:
            return bool(connection.execute(
                """UPDATE competition_challenges SET state='ready'
                   WHERE id=%s AND state IN ('discovered','preparing','ready')
                   AND (deadline_at IS NULL OR deadline_at>now()) RETURNING id""", (challenge_id,),
            ).fetchone())

    def mark_external_solved(self, challenge_id: str) -> dict:
        """Record a platform-reported solved challenge without inventing a flag.

        ``solved`` here is an external fact.  It deliberately does not create
        a submission or WP job because no local Member candidate was verified.
        """
        with self.db.connect() as connection:
            row = connection.execute(
                """UPDATE competition_challenges
                   SET state='solved', metadata=metadata || '{"external_solved": true}'::jsonb
                   WHERE id=%s AND state NOT IN ('solved','cancelled')
                   RETURNING *""",
                (challenge_id,),
            ).fetchone()
            if row is None:
                row = connection.execute(
                    "SELECT * FROM competition_challenges WHERE id=%s", (challenge_id,)
                ).fetchone()
            if row is None:
                raise KeyError(challenge_id)
            return row

    def get_run(self, run_id: str) -> dict:
        with self.db.connect() as connection:
            row = connection.execute(
                "SELECT * FROM competition_runs WHERE id=%s", (run_id,),
            ).fetchone()
            if row is None:
                raise KeyError(run_id)
            return row

    def active_run(self) -> dict | None:
        with self.db.connect() as connection:
            return connection.execute(
                """SELECT * FROM competition_runs
                   WHERE status NOT IN ('finished','stopped')
                   ORDER BY created_at DESC LIMIT 1"""
            ).fetchone()

    def list_runs(self, limit: int = 50) -> list[dict]:
        with self.db.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM competition_runs ORDER BY created_at DESC LIMIT %s",
                (max(1, min(limit, 200)),),
            ).fetchall()
            return [
                {**row, "config_snapshot": _redact_snapshot(row.get("config_snapshot"))}
                for row in rows
            ]

    def update_limits(self, run_id: str, limits: dict, *, revision: int) -> dict:
        """Patch mutable run limits with optimistic revision control."""
        if not isinstance(limits, dict):
            raise InputValidationError("limits must be an object")
        allowed = {"max_concurrent_tasks", "total_cpu", "remote_concurrency"}
        unknown = set(limits) - allowed
        if unknown:
            raise ValueError(f"unknown run limit(s): {sorted(unknown)}")
        cleaned: dict[str, int] = {}
        for key, value in limits.items():
            try:
                number = int(value)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{key} must be an integer") from exc
            if number < 0 or number > 1000:
                raise ValueError(f"{key} must be between 0 and 1000")
            cleaned[key] = number
        with self.db.connect() as connection:
            self._lock(connection, run_id)
            row = connection.execute(
                "SELECT revision,limits FROM competition_runs WHERE id=%s FOR UPDATE",
                (run_id,),
            ).fetchone()
            if row is None:
                raise KeyError(run_id)
            if int(row["revision"]) != int(revision):
                raise CompetitionConflict("stale run revision")
            current = row.get("limits") or {}
            if isinstance(current, str):
                try:
                    current = json.loads(current)
                except (TypeError, ValueError):
                    current = {}
            merged = {**(current if isinstance(current, dict) else {}), **cleaned}
            updated = connection.execute(
                """UPDATE competition_runs SET limits=%s,revision=revision+1,updated_at=now()
                   WHERE id=%s AND revision=%s RETURNING *""",
                (Jsonb(merged), run_id, revision),
            ).fetchone()
            if updated is None:
                raise CompetitionConflict("stale run revision")
            return updated

    def member_snapshot(self, run_id: str) -> list[dict]:
        active = {row["member"]: row for row in self.assignments(run_id, active_only=True)}
        result = []
        for member in MEMBER_NAMES:
            assignment = active.get(member)
            result.append({
                "member": member,
                "state": "idle" if assignment is None else assignment["role"],
                "assignment": assignment,
            })
        return result

    def link_project(self, challenge_id: str, project_id: str) -> dict:
        with self.db.connect() as connection:
            row = connection.execute(
                """UPDATE competition_challenges SET project_id=%s
                   WHERE id=%s AND (project_id IS NULL OR project_id=%s) RETURNING *""",
                (project_id, challenge_id, project_id),
            ).fetchone()
            if row is None:
                raise CompetitionConflict("challenge is already linked to another project")
            return row

    def challenge_for_project(self, run_id: str, project_id: str) -> dict | None:
        with self.db.connect() as connection:
            return connection.execute(
                """SELECT c.* FROM competition_challenges c
                   JOIN competition_run_challenges rc ON rc.challenge_id=c.id
                   WHERE rc.run_id=%s AND c.project_id=%s""",
                (run_id, project_id),
            ).fetchone()

    def set_challenge_state(self, challenge_id: str, state: str) -> dict:
        allowed = {
            "discovered", "preparing", "ready", "assigned", "solving", "solved",
            "expired", "withdrawn", "cancelled", "blocked", "exhausted",
        }
        if state not in allowed:
            raise ValueError("invalid challenge state")
        with self.db.connect() as connection:
            row = connection.execute(
                "UPDATE competition_challenges SET state=%s WHERE id=%s RETURNING *",
                (state, challenge_id),
            ).fetchone()
            if row is None:
                raise KeyError(challenge_id)
            return row

    def claim_run_lease(self, run_id: str, owner: str, *, seconds: int = 30) -> bool:
        if not owner or seconds < 5 or seconds > 300:
            raise ValueError("invalid run lease")
        with self.db.connect() as connection:
            return bool(connection.execute(
                """UPDATE competition_runs SET lease_owner=%s,
                   lease_expires_at=now()+(%s*interval '1 second')
                   WHERE id=%s AND status NOT IN ('finished','stopped')
                   AND (lease_owner=%s OR lease_expires_at IS NULL OR lease_expires_at<=now())
                   RETURNING id""",
                (owner, seconds, run_id, owner),
            ).fetchone())

    def schedule_next_sync(self, run_id: str, *, seconds: int = 120, error: str | None = None) -> None:
        with self.db.connect() as connection:
            connection.execute(
                """UPDATE competition_runs SET next_sync_at=now()+(%s*interval '1 second'),
                   last_error=%s,updated_at=now() WHERE id=%s""",
                (max(1, seconds), error, run_id),
            )

from __future__ import annotations

import json

from psycopg.types.json import Jsonb

from backend.competition.repositories.support import (
    _redact_snapshot,
)
from backend.core.config import MEMBER_NAMES


class RunViewsMixin:
    """Run observations, API snapshots and capacity views.

    Uses the facade-owned state and locks; do not instantiate separately.
    """

    def append_run_event(self, run_id: str, kind: str, payload: dict | None = None) -> dict:
        if not kind or len(kind) > 120:
            raise ValueError("event kind is required")
        with self.db.connect() as connection:
            if not connection.execute(
                "SELECT 1 FROM competition_runs WHERE id=%s", (run_id,),
            ).fetchone():
                raise KeyError(run_id)
            return connection.execute(
                """INSERT INTO competition_run_events (run_id,kind,payload)
                   VALUES (%s,%s,%s) RETURNING *""",
                (run_id, kind, Jsonb(payload or {})),
            ).fetchone()

    def run_events(self, run_id: str, after: int = 0, limit: int = 200) -> list[dict]:
        with self.db.connect() as connection:
            if not connection.execute(
                "SELECT 1 FROM competition_runs WHERE id=%s", (run_id,),
            ).fetchone():
                raise KeyError(run_id)
            return connection.execute(
                """SELECT * FROM competition_run_events
                   WHERE run_id=%s AND event_id>%s ORDER BY event_id LIMIT %s""",
                (run_id, max(0, after), max(1, min(limit, 1000))),
            ).fetchall()

    def observe_run(self, run_id: str, owner: str, *, resource_capacity: dict | None = None) -> dict:
        """Persist a compact, redacted health sample for a competition run.

        The sample is intentionally derived from durable rows rather than
        process-local counters, so it remains useful after a coordinator
        restart and can expose replay/lease pressure to operators.
        """
        if not owner:
            raise ValueError("observation owner is required")
        with self.db.connect() as connection:
            run = connection.execute(
                "SELECT id,next_sync_at FROM competition_runs WHERE id=%s",
                (run_id,),
            ).fetchone()
            if run is None:
                raise KeyError(run_id)
            assignment_rows = connection.execute(
                """SELECT role,count(*) AS count FROM competition_assignments
                   WHERE run_id=%s AND released_at IS NULL GROUP BY role""",
                (run_id,),
            ).fetchall()
            assignment_counts = {row["role"]: int(row["count"]) for row in assignment_rows}
            pending_challenges = connection.execute(
                """SELECT count(*) AS count FROM competition_challenges c
                   JOIN competition_run_challenges rc ON rc.challenge_id=c.id
                   WHERE rc.run_id=%s AND c.state IN ('ready','assigned','solving')""",
                (run_id,),
            ).fetchone()["count"]
            submission_rows = connection.execute(
                """SELECT status,count(*) AS count FROM competition_submissions
                   WHERE run_id=%s GROUP BY status""",
                (run_id,),
            ).fetchall()
            submission_counts = {
                row["status"]: int(row["count"]) for row in submission_rows
            }
            wp_rows = connection.execute(
                """SELECT status,count(*) AS count FROM competition_wp_jobs
                   WHERE run_id=%s GROUP BY status""",
                (run_id,),
            ).fetchall()
            wp_counts = {row["status"]: int(row["count"]) for row in wp_rows}
            instance_rows = connection.execute(
                """SELECT state,count(*) AS count FROM competition_instances
                   WHERE run_id=%s GROUP BY state""",
                (run_id,),
            ).fetchall()
            instance_counts = {row["state"]: int(row["count"]) for row in instance_rows}
            replay_backlog = connection.execute(
                """SELECT count(*) AS count
                   FROM competition_messages m
                   LEFT JOIN competition_message_cursors cur
                     ON cur.session_id=(m.envelope->>'receiver_session_id')
                   WHERE m.run_id=%s AND m.sequence>COALESCE(cur.sequence,0)""",
                (run_id,),
            ).fetchone()["count"]
            artifact_bytes = connection.execute(
                """SELECT COALESCE(sum(a.size_bytes),0) AS bytes
                   FROM competition_artifacts a
                   JOIN competition_challenges c ON c.id=a.challenge_id
                   JOIN competition_run_challenges rc ON rc.challenge_id=c.id
                   WHERE rc.run_id=%s""",
                (run_id,),
            ).fetchone()["bytes"]
            engine_leases = connection.execute(
                """SELECT p.engine_kind,count(*) AS count
                   FROM projects p
                   JOIN competition_challenges c ON c.project_id=p.id
                   JOIN competition_run_challenges rc ON rc.challenge_id=c.id
                   WHERE rc.run_id=%s AND p.engine_owner IS NOT NULL
                     AND p.engine_lease_expires_at>now()
                   GROUP BY p.engine_kind""",
                (run_id,),
            ).fetchall()
            engine_counts = {
                row["engine_kind"] or "unknown": int(row["count"])
                for row in engine_leases
            }
            sync_lag = connection.execute(
                """SELECT GREATEST(0,EXTRACT(EPOCH FROM (now()-next_sync_at))) AS seconds
                   FROM competition_runs WHERE id=%s""",
                (run_id,),
            ).fetchone()["seconds"]
            payload = {
                "capacity": {
                    "total": len(MEMBER_NAMES),
                    "solving": assignment_counts.get("primary", 0),
                    "collaborating": assignment_counts.get("helper", 0),
                    "writing": assignment_counts.get("wp", 0),
                    "occupied": sum(assignment_counts.values()),
                },
                "pending_challenges": int(pending_challenges),
                "submissions": submission_counts,
                "wp": wp_counts,
                "instances": instance_counts,
                "replay_backlog": int(replay_backlog),
                "engine_leases": engine_counts,
                "sync_lag_seconds": round(float(sync_lag or 0), 3),
                "artifact_bytes": int(artifact_bytes or 0),
            }
            if resource_capacity is not None:
                payload["resource_capacity"] = resource_capacity
            return connection.execute(
                """INSERT INTO competition_run_observations (run_id,owner,payload)
                   VALUES (%s,%s,%s) RETURNING *""",
                (run_id, owner, Jsonb(payload)),
            ).fetchone()

    def observations(self, run_id: str, *, limit: int = 100) -> list[dict]:
        with self.db.connect() as connection:
            if not connection.execute(
                "SELECT 1 FROM competition_runs WHERE id=%s", (run_id,)
            ).fetchone():
                raise KeyError(run_id)
            return connection.execute(
                """SELECT * FROM competition_run_observations
                   WHERE run_id=%s ORDER BY observation_id DESC LIMIT %s""",
                (run_id, max(1, min(limit, 1000))),
            ).fetchall()

    def challenges(self, run_id: str) -> list[dict]:
        with self.db.connect() as connection:
            return connection.execute(
                """SELECT c.* FROM competition_challenges c
                   JOIN competition_run_challenges rc ON rc.challenge_id=c.id
                   WHERE rc.run_id=%s ORDER BY c.external_id,c.id""",
                (run_id,),
            ).fetchall()

    def run_snapshot(self, run_id: str) -> dict:
        run = self.get_run(run_id)
        run = dict(run)
        snapshot = run.get("config_snapshot")
        if isinstance(snapshot, (dict, list)):
            run["config_snapshot"] = _redact_snapshot(snapshot)
        challenges = self.challenges(run_id)
        assignments = self.assignments(run_id, active_only=True)
        by_challenge: dict[str, list[dict]] = {}
        for assignment in assignments:
            by_challenge.setdefault(assignment["challenge_id"], []).append(assignment)
        challenge_views = []
        for challenge in challenges:
            item = dict(challenge)
            item["assignments"] = by_challenge.get(challenge["id"], [])
            challenge_views.append(item)
        solving = sum(a["role"] in {"primary", "helper"} for a in assignments)
        writing = sum(a["role"] == "wp" for a in assignments)
        remote_challenge_ids = {
            item["id"] for item in challenges if bool((item.get("metadata") or {}).get("remote"))
        }
        local_used = len({a["challenge_id"] for a in assignments
                          if a["role"] != "wp" and a["challenge_id"] not in remote_challenge_ids})
        with self.db.connect() as connection:
            remote_used = int(connection.execute(
                """SELECT count(*) AS count FROM competition_instances WHERE run_id=%s
                   AND state NOT IN ('stopped','expired','stop_abandoned')""",
                (run_id,),
            ).fetchone()["count"])
            observation = connection.execute(
                """SELECT payload->'resource_capacity' AS capacity FROM competition_run_observations
                   WHERE run_id=%s AND payload ? 'resource_capacity'
                   ORDER BY observation_id DESC LIMIT 1""", (run_id,),
            ).fetchone()
        observed = observation["capacity"] if observation else {}
        raw_limits = run.get("limits") or {}
        if isinstance(raw_limits, str):
            try:
                raw_limits = json.loads(raw_limits)
            except (TypeError, ValueError):
                raw_limits = {}
        snapshot_limits = (run.get("config_snapshot") or {}).get("limits_snapshot", {})
        spec = (run.get("config_snapshot") or {}).get("workflow_spec", {})
        local_limit = int(
            (raw_limits or {}).get(
                "max_concurrent_tasks",
                (observed.get("local") or {}).get("limit", (snapshot_limits or {}).get("max_concurrent_tasks", 0)),
            )
            or 0
        )
        remote_limit = int(raw_limits.get("remote_concurrency", (observed.get("remote") or {}).get(
            "limit", spec.get("remote_concurrency") or snapshot_limits.get("remote_concurrency", spec.get("remote_instance_limit", 0)),
        )) or 0)
        remote_source = "run" if "remote_concurrency" in raw_limits else (observed.get("remote") or {}).get(
            "source", "workflow.remote_concurrency" if spec.get("remote_concurrency") else snapshot_limits.get(
                "remote_source", "workflow.remote_instance_limit" if spec.get("remote_instance_limit") else "unreported",
            ),
        )
        return {
            "run": run,
            "challenges": challenge_views,
            "capacity": {
                "total": len(MEMBER_NAMES),
                "solving": solving,
                "writing": writing,
                "collaborating": sum(a["role"] == "helper" for a in assignments),
                "idle": max(0, len(MEMBER_NAMES) - len(assignments)),
            },
            "resource_capacity": {
                "local": {"used": local_used, "limit": local_limit, "remaining": max(0, local_limit - local_used),
                           "source": "run" if "max_concurrent_tasks" in raw_limits else (observed.get("local") or {}).get("source", "config_snapshot"),
                           "challenge_count": len(challenges) - len(remote_challenge_ids)},
                "remote": {"used": remote_used, "limit": remote_limit, "remaining": max(0, remote_limit - remote_used),
                            "source": remote_source, "challenge_count": len(remote_challenge_ids)},
            },
        }

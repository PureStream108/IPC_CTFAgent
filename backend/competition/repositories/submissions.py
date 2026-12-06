from __future__ import annotations

import hashlib

from psycopg.types.json import Jsonb

from backend.competition.repositories.support import (
    CompetitionConflict,
    new_id,
)
from backend.platform.verdict import cooldown_seconds


class SubmissionRepositoryMixin:
    """Idempotent flag queue, submission claims and platform verdict state.

    Uses the facade-owned state and locks; do not instantiate separately.
    """

    def queue_candidate(self, assignment: dict, flag: str, evidence: str, generation: int) -> dict:
        flag = flag.strip()
        if not flag or len(flag)>4096 or not evidence.strip() or len(evidence)>12000:
            raise ValueError("one Flag candidate and its derivation evidence are required")
        with self.db.connect() as connection:
            self._lock(connection, assignment["run_id"])
            row = connection.execute(
                """SELECT c.* FROM competition_challenges c JOIN competition_assignments a ON a.challenge_id=c.id
                   JOIN competition_runs r ON r.id=a.run_id
                   WHERE a.id=%s AND a.lease_owner=%s AND a.epoch=%s AND a.released_at IS NULL
                   AND a.lease_expires_at>now() AND c.deadline_at>now() AND c.state='solving'
                   AND r.status='running' AND a.role<>'wp' FOR UPDATE OF c""",
                (assignment["id"], assignment["lease_owner"], assignment["epoch"]),
            ).fetchone()
            if not row or row["instance_generation"] != generation:
                raise CompetitionConflict("candidate belongs to an inactive assignment or stale instance")
            return connection.execute(
                """INSERT INTO competition_submissions
                   (id,challenge_id,run_id,session_id,member,candidate,candidate_hash,evidence,instance_generation)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT (challenge_id,candidate_hash) DO UPDATE SET
                     candidate_hash=EXCLUDED.candidate_hash,
                     status=CASE
                       WHEN competition_submissions.platform_submission_id IS NULL
                        AND competition_submissions.status IN ('unknown','error')
                       THEN 'queued' ELSE competition_submissions.status END
                   RETURNING id,status""",
                (new_id(), row["id"], assignment["run_id"], assignment["session_id"], assignment["member"], flag,
                 hashlib.sha256(flag.encode()).hexdigest(), evidence, generation),
            ).fetchone()

    def queue_recovered_candidate(
        self, run_id: str, challenge_id: str, flag: str, evidence: str
    ) -> dict:
        """Bridge a durable candidate produced by the legacy Project runtime.

        The latest solver assignment determines authorship and session.  This
        path is coordinator-only; public callers must use ``queue_candidate``
        so their live lease and instance generation are fenced.
        """
        normalized = flag.strip()
        if not normalized or not evidence.strip():
            raise ValueError("candidate and evidence are required")
        with self.db.connect() as connection:
            self._lock(connection, run_id)
            challenge = connection.execute(
                """SELECT c.* FROM competition_challenges c
                   JOIN competition_run_challenges rc ON rc.challenge_id=c.id
                   WHERE c.id=%s AND rc.run_id=%s FOR UPDATE OF c""",
                (challenge_id, run_id),
            ).fetchone()
            if challenge is None or challenge["state"] not in {"assigned", "solving"}:
                raise CompetitionConflict("challenge is not accepting candidates")
            assignment = connection.execute(
                """SELECT * FROM competition_assignments
                   WHERE run_id=%s AND challenge_id=%s AND role<>'wp'
                   ORDER BY released_at NULLS FIRST, id DESC LIMIT 1""",
                (run_id, challenge_id),
            ).fetchone()
            if assignment is None:
                raise CompetitionConflict("candidate has no solver session")
            return connection.execute(
                """INSERT INTO competition_submissions
                   (id,challenge_id,run_id,session_id,member,candidate,candidate_hash,
                    evidence,instance_generation)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT (challenge_id,candidate_hash) DO UPDATE SET
                     candidate_hash=EXCLUDED.candidate_hash,
                     status=CASE
                       WHEN competition_submissions.platform_submission_id IS NULL
                        AND competition_submissions.status IN ('unknown','error')
                       THEN 'queued' ELSE competition_submissions.status END
                   RETURNING id,status""",
                (
                    new_id(), challenge_id, run_id, assignment["session_id"],
                    assignment["member"], normalized,
                    hashlib.sha256(normalized.encode()).hexdigest(), evidence,
                    challenge["instance_generation"],
                ),
            ).fetchone()

    def claim_submission(self, run_id: str) -> dict | None:
        with self.db.connect() as connection:
            self._lock(connection, run_id)
            return connection.execute(
                """UPDATE competition_submissions SET status='submitting',submitted_at=now()
                   WHERE id=(SELECT s.id FROM competition_submissions s
                     JOIN competition_challenges c ON c.id=s.challenge_id
                     JOIN competition_runs r ON r.id=s.run_id
                     WHERE s.run_id=%s AND s.status='queued' AND r.status='running'
                     AND c.state='solving' AND c.deadline_at>now()
                     AND c.instance_generation=s.instance_generation
                     AND (c.next_submission_at IS NULL OR c.next_submission_at<=now())
                     AND NOT EXISTS (SELECT 1 FROM competition_submissions other
                       WHERE other.challenge_id=s.challenge_id
                         AND other.status IN ('submitting','pending','auth_required'))
                     ORDER BY s.created_at LIMIT 1) RETURNING *""", (run_id,),
            ).fetchone()

    def finish_submission(self, submission_id: str, result: dict) -> dict:
        status = result["verdict"]
        if status == "pending" and not result.get("submission_id"):
            status = "unknown"
        if status not in {"correct", "wrong", "pending", "unknown", "rate_limited", "auth_required", "rejected"}:
            raise ValueError("unknown verdict state")
        with self.db.connect() as connection:
            owner_run = connection.execute(
                "SELECT run_id FROM competition_submissions WHERE id=%s",
                (submission_id,),
            ).fetchone()
            if not owner_run:
                raise KeyError(submission_id)
            self._lock(connection, owner_run["run_id"])
            row = connection.execute("SELECT * FROM competition_submissions WHERE id=%s FOR UPDATE", (submission_id,)).fetchone()
            if not row:
                raise KeyError(submission_id)
            if row["status"] in {"correct", "wrong"}:
                return row
            challenge = connection.execute("SELECT * FROM competition_challenges WHERE id=%s FOR UPDATE", (row["challenge_id"],)).fetchone()
            connection.execute(
                """UPDATE competition_submissions SET status=%s,verdict=%s,platform_submission_id=%s WHERE id=%s""",
                (status, Jsonb(result), result.get("submission_id"), submission_id),
            )
            if status == "correct" and "challenge_complete" in result:
                progress = dict((challenge.get("metadata") or {}).get("flag_progress") or {})
                for key in ("correct_flag_count", "total_flag_count", "challenge_complete", "cumulative_score"):
                    if result.get(key) is not None:
                        if key == "correct_flag_count":
                            progress[key] = max(int(progress.get(key) or 0), int(result[key]))
                        elif key == "challenge_complete":
                            progress[key] = bool(progress.get(key)) or bool(result[key])
                        else:
                            progress[key] = result[key]
                indices = set(progress.get("matched_indices", []))
                if result.get("matched_flag_index") is not None:
                    indices.add(result["matched_flag_index"])
                progress["matched_indices"] = sorted(indices)
                connection.execute("UPDATE competition_challenges SET metadata=metadata || %s WHERE id=%s",
                                   (Jsonb({"flag_progress": progress}), challenge["id"]))
            if status == "wrong" and challenge["state"] != "solved":
                wrong_count = challenge["wrong_count"] + 1
                connection.execute(
                    """UPDATE competition_challenges SET wrong_count=%s,
                       next_submission_at=now()+(%s * interval '1 second') WHERE id=%s""",
                    (wrong_count, cooldown_seconds(wrong_count), challenge["id"]),
                )
            elif status == "rate_limited":
                connection.execute(
                    """UPDATE competition_challenges c SET next_submission_at=GREATEST(
                       COALESCE(next_submission_at,now()),now()+(%s*interval '1 second'))
                       FROM competition_run_challenges rc WHERE c.id=rc.challenge_id AND rc.run_id=%s""",
                    (max(1, int(result.get("retry_after") or 60)), row["run_id"]),
                )
                connection.execute("UPDATE competition_submissions SET status='queued' WHERE id=%s", (submission_id,))
            return {**row, "status": status, "verdict": result}

    def finalize_correct_challenge(self, connection, run_id: str, challenge_id: str) -> None:
        """Commit solved/WP in the caller's verified-flag closeout transaction."""
        self._lock(connection, run_id)
        submission = connection.execute(
            """SELECT * FROM competition_submissions
               WHERE run_id=%s AND challenge_id=%s AND status='correct'
                 AND COALESCE((verdict->>'challenge_complete')::boolean, true)
               ORDER BY created_at,id LIMIT 1 FOR UPDATE""",
            (run_id, challenge_id),
        ).fetchone()
        if submission is None:
            raise CompetitionConflict("closeout requires a correct platform verdict")
        connection.execute(
            "UPDATE competition_challenges SET state='solved' WHERE id=%s", (challenge_id,),
        )
        connection.execute(
            """INSERT INTO competition_wp_jobs (challenge_id,run_id,member,session_id)
               VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
            (challenge_id, run_id, submission["member"], submission["session_id"]),
        )

    def reconcile_inflight_submissions(self, run_id: str, *, grace_seconds: int = 30) -> int:
        """Move abandoned ``submitting`` rows to queryable ``unknown``.

        The transition is intentionally conservative: a fresh request may
        still be in flight, so only rows older than the bounded grace period
        are reclaimed.  Unknown rows are never requeued blindly.
        """
        if grace_seconds < 0 or grace_seconds > 3600:
            raise ValueError("invalid submission reconciliation grace")
        with self.db.connect() as connection:
            cursor = connection.execute(
                """UPDATE competition_submissions
                   SET status='unknown', verdict=COALESCE(verdict, '{"verdict":"unknown","reason":"worker restarted"}'::jsonb)
                   WHERE run_id=%s AND status='submitting'
                     AND submitted_at < now()-(%s*interval '1 second')""",
                (run_id, grace_seconds),
            )
            return cursor.rowcount

    def submission(self, submission_id: str, *, reveal_candidate: bool = False) -> dict:
        with self.db.connect() as connection:
            row = connection.execute(
                "SELECT * FROM competition_submissions WHERE id=%s", (submission_id,),
            ).fetchone()
            if row is None:
                raise KeyError(submission_id)
            if not reveal_candidate:
                row = dict(row)
                row.pop("candidate", None)
            return row

from __future__ import annotations

from backend.competition.repositories.support import (
    CompetitionConflict,
    new_id,
)


class WriteupRepositoryMixin:
    """Writeup job claims and fenced completion.

    Uses the facade-owned state and locks; do not instantiate separately.
    """

    def claim_wp_job(self, run_id: str, owner: str, *, require_verified: bool = False) -> dict | None:
        with self.db.connect() as connection:
            self._lock(connection, run_id)
            verified_filter = """
                   AND EXISTS (SELECT 1 FROM competition_challenges c
                               JOIN projects p ON p.id=c.project_id
                               WHERE c.id=w.challenge_id AND p.status='solved' AND p.flag IS NOT NULL)""" if require_verified else ""
            job = connection.execute(
                f"""SELECT w.* FROM competition_wp_jobs w
                   JOIN competition_runs r ON r.id=w.run_id
                   WHERE w.run_id=%s AND w.status IN ('pending','deferred')
                   AND w.attempts < 5
                   {verified_filter}
                   AND w.next_attempt_at<=now()
                   AND NOT EXISTS (SELECT 1 FROM competition_assignments a
                     WHERE a.member=w.member AND a.released_at IS NULL)
                   AND NOT EXISTS (SELECT 1 FROM competition_assignments a
                     WHERE a.challenge_id=w.challenge_id AND a.released_at IS NULL)
                   AND r.status IN ('running','paused','draining','finished')
                   ORDER BY w.next_attempt_at,w.challenge_id LIMIT 1 FOR UPDATE OF w""",
                (run_id,),
            ).fetchone()
            if job is None:
                return None
            assignment = connection.execute(
                """INSERT INTO competition_assignments
                   (id,run_id,challenge_id,session_id,member,role,position,
                    lease_owner,lease_expires_at,wp_deadline_at)
                   VALUES (%s,%s,%s,%s,%s,'wp',1,%s,
                    now()+interval '10 minutes',now()+interval '10 minutes')
                   RETURNING *""",
                (
                    new_id(), run_id, job["challenge_id"], job["session_id"],
                    job["member"], owner,
                ),
            ).fetchone()
            connection.execute(
                """UPDATE competition_wp_jobs SET status='running',attempts=attempts+1
                   WHERE challenge_id=%s""",
                (job["challenge_id"],),
            )
            self._sync_assignment_writer(connection, assignment, seconds=600)
            return {"job": {**job, "status": "running", "attempts": job["attempts"] + 1},
                    "assignment": assignment}

    def finish_wp_job(
        self, assignment: dict, *, artifact_path: str | None = None,
        error: str | None = None,
    ) -> dict:
        with self.db.connect() as connection:
            self._lock(
                connection,
                assignment.get("run_id")
                or self._run_of_assignment(connection, assignment["id"]),
            )
            active = connection.execute(
                """SELECT * FROM competition_assignments
                   WHERE id=%s AND role='wp' AND lease_owner=%s AND epoch=%s
                   AND released_at IS NULL FOR UPDATE""",
                (assignment["id"], assignment["lease_owner"], assignment["epoch"]),
            ).fetchone()
            if active is None:
                raise CompetitionConflict("WP writer lost its assignment")
            if artifact_path:
                job = connection.execute(
                    """UPDATE competition_wp_jobs SET status='done',artifact_path=%s,last_error=NULL
                       WHERE challenge_id=%s RETURNING *""",
                    (artifact_path, assignment["challenge_id"]),
                ).fetchone()
            else:
                attempts = connection.execute(
                    "SELECT attempts FROM competition_wp_jobs WHERE challenge_id=%s",
                    (assignment["challenge_id"],),
                ).fetchone()["attempts"]
                if attempts >= 5:
                    job = connection.execute(
                        """UPDATE competition_wp_jobs SET status='failed',last_error=%s,
                           next_attempt_at=now() WHERE challenge_id=%s RETURNING *""",
                        ((error or "WP attempt failed; retry limit exceeded")[:2000], assignment["challenge_id"]),
                    ).fetchone()
                else:
                    delay = min(3600, 60 * (2 ** min(attempts - 1, 6)))
                    job = connection.execute(
                        """UPDATE competition_wp_jobs SET status='deferred',last_error=%s,
                           next_attempt_at=now()+(%s*interval '1 second')
                           WHERE challenge_id=%s RETURNING *""",
                        ((error or "WP attempt failed")[:2000], delay, assignment["challenge_id"]),
                    ).fetchone()
            connection.execute(
                """UPDATE competition_assignments SET released_at=now(),epoch=epoch+1
                   WHERE id=%s""",
                (assignment["id"],),
            )
            self._expire_assignment_writers(connection, [active["session_id"]])
            return job

from __future__ import annotations

import uuid

from psycopg.types.json import Jsonb

from backend.competition.repositories.support import (
    WRITER_LEASE_SECONDS,
    CompetitionConflict,
    new_id,
)
from backend.core.config import MEMBER_NAMES


class AssignmentRepositoryMixin:
    """Seat ownership and writer fences within per-run transactions.

    Uses the facade-owned state and locks; do not instantiate separately.
    """

    def assign(self, run_id: str, challenge_id: str, member: str, owner: str, *, role: str = "primary") -> dict:
        if member not in MEMBER_NAMES or role not in {"primary", "helper"} or not owner:
            raise ValueError("invalid Member assignment")
        with self.db.connect() as connection:
            self._lock(connection, run_id)
            row = connection.execute(
                """SELECT c.*,r.status AS run_status FROM competition_challenges c
                   JOIN competition_run_challenges rc ON rc.challenge_id=c.id
                   JOIN competition_runs r ON r.id=rc.run_id
                   WHERE c.id=%s AND r.id=%s FOR UPDATE OF c,r""", (challenge_id, run_id),
            ).fetchone()
            if not row or row["run_status"] != "running" or row["state"] not in {"ready", "solving"}:
                raise CompetitionConflict("challenge is not ready in an active run")
            expired = connection.execute(
                "SELECT 1 FROM competition_challenges WHERE id=%s AND deadline_at<=now()", (challenge_id,),
            ).fetchone()
            if expired:
                raise CompetitionConflict("challenge deadline has passed")
            positions = connection.execute(
                """SELECT position FROM competition_assignments
                   WHERE challenge_id=%s AND released_at IS NULL""", (challenge_id,),
            ).fetchall()
            if (role == "primary" and positions) or (role == "helper" and len(positions) != 1):
                raise CompetitionConflict("invalid primary/helper occupancy")
            if connection.execute(
                "SELECT 1 FROM competition_assignments WHERE member=%s AND released_at IS NULL", (member,),
            ).fetchone():
                raise CompetitionConflict("Member is already occupied")
            position = next(p for p in (1, 2) if p not in {x["position"] for x in positions})
            previous = connection.execute(
                """SELECT id FROM competition_sessions WHERE run_id=%s AND challenge_id=%s AND member=%s
                   ORDER BY created_at DESC LIMIT 1""", (run_id, challenge_id, member),
            ).fetchone()
            session_id = previous["id"] if previous else new_id()
            if previous is None:
                connection.execute(
                    "INSERT INTO competition_sessions (id,run_id,challenge_id,member) VALUES (%s,%s,%s,%s)",
                    (session_id, run_id, challenge_id, member),
                )
            self._ensure_agent_session(
                connection, session_id, run_id, challenge_id, role=role
            )
            # The attempt clock starts when the *attempt* starts, not when any
            # seat joins it. It no longer drives a park (the time-slice rule is
            # gone), but the timestamp stays accurate for diagnostics and for a
            # future retry policy that wants the real attempt window.
            connection.execute(
                """UPDATE competition_challenges SET state='solving',
                   first_assigned_at=COALESCE(first_assigned_at,now()),
                   attempt_started_at=CASE WHEN %s THEN now() ELSE attempt_started_at END,
                   metadata=metadata-'retry_at',
                   deadline_at=COALESCE(deadline_at,now()+interval '5 hours') WHERE id=%s""",
                (not positions, challenge_id),
            )
            assignment = connection.execute(
                """INSERT INTO competition_assignments
                   (id,run_id,challenge_id,session_id,member,role,position,lease_owner,lease_expires_at)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,now()+interval '300 seconds') RETURNING *""",
                (new_id(), run_id, challenge_id, session_id, member, role, position, owner),
            ).fetchone()
            self._sync_assignment_writer(connection, assignment)
            # A seated challenge is no longer waiting in the park queue: clear
            # its rank so a later park is the only thing that can reorder it.
            connection.execute(
                """UPDATE competition_challenges
                   SET metadata = metadata || '{"parked_rank": 0}'::jsonb WHERE id=%s""",
                (challenge_id,),
            )
        if previous is not None:
            metadata = row.get("metadata") or {}
            self.append_run_event(
                run_id, "session.resumed",
                {
                    "challenge_id": challenge_id,
                    "member": member,
                    "session_id": session_id,
                    "attempts": int(metadata.get("attempts") or 0),
                },
            )
        return assignment

    @staticmethod
    def _sync_assignment_writer(
        connection, assignment: dict, *, seconds: int = WRITER_LEASE_SECONDS
    ) -> None:
        """Project a seat's lease onto ``agent_session_writers``.

        The assignment lease stays authoritative for *whether* a write is
        allowed, but liveness has to be observable per worker, and only the
        writer table has a row the worker itself can renew.  Owner and epoch are
        therefore mirrored from the assignment so the two fences can never
        disagree about who holds the seat -- a handoff that advanced only one of
        them would leave the Member unable to write.

        ``lease_expires_at`` is seeded rather than mirrored: it is the worker's
        own proof of life from here on (see ``renew_assignment_writer``), so a
        fresh seat gets one interval of grace to start renewing.

        The epoch guard makes the projection monotonic.  A straggler holding an
        older epoch must not be able to rewrite the row a newer owner installed.
        """
        connection.execute(
            """INSERT INTO agent_session_writers
                 (session_id,worker_kind,owner,epoch,lease_expires_at,last_renewed_at)
               VALUES (%s,'competition-assignment',%s,%s,
                       now()+(%s*interval '1 second'),now())
               ON CONFLICT (session_id) DO UPDATE
                 SET worker_kind='competition-assignment',
                     owner=EXCLUDED.owner,
                     epoch=EXCLUDED.epoch,
                     lease_expires_at=EXCLUDED.lease_expires_at,
                     last_renewed_at=now()
               WHERE agent_session_writers.epoch<=EXCLUDED.epoch""",
            (
                assignment["session_id"], assignment["lease_owner"],
                assignment["epoch"], max(1, seconds),
            ),
        )

    @staticmethod
    def _expire_assignment_writers(connection, session_ids) -> None:
        """Mark the writer rows of released seats as no longer live.

        Without this a released seat keeps a future ``lease_expires_at``, and
        every health signal derived from the writer table would report a worker
        that has already gone away.
        """
        identifiers = [identifier for identifier in session_ids if identifier]
        if not identifiers:
            return
        connection.execute(
            """UPDATE agent_session_writers SET lease_expires_at=now()
               WHERE session_id=ANY(%s) AND worker_kind='competition-assignment'""",
            (identifiers,),
        )

    @staticmethod
    def _ensure_agent_session(
        connection, session_id: str, run_id: str, challenge_id: str | None,
        *, role: str = "primary",
    ) -> None:
        """Back the seat with a row in the unified agent session table.

        ``agent_sessions`` is now the durable transcript owner; the legacy
        ``competition_sessions`` row is retained as a read-only view and shares
        the same id so child foreign keys resolve either way.  A helper seat
        attaches as a child session of the challenge's primary session: the
        writer fence admits a single owner per session, so two Members writing
        one transcript would corrupt turn numbering.
        """
        from backend.agent.session import competition_task_key

        task_key = competition_task_key(run_id, challenge_id)
        if connection.execute(
            "SELECT 1 FROM agent_sessions WHERE id=%s", (session_id,)
        ).fetchone():
            return
        parent = None
        reason = None
        if role == "helper":
            parent_row = connection.execute(
                """SELECT id FROM agent_sessions
                   WHERE task_key=%s AND parent_session_id IS NULL
                   ORDER BY created_at LIMIT 1""",
                (task_key,),
            ).fetchone()
            if parent_row is not None and parent_row["id"] != session_id:
                parent = parent_row["id"]
                reason = "helper"
        if parent is None:
            connection.execute(
                """UPDATE agent_sessions SET state='superseded',updated_at=now()
                   WHERE task_key=%s AND parent_session_id IS NULL AND state='active'""",
                (task_key,),
            )
        connection.execute(
            """INSERT INTO agent_sessions
               (id,kind,task_key,parent_session_id,lineage_reason,provider_session_id)
               VALUES (%s,'competition',%s,%s,%s,%s)
               ON CONFLICT (id) DO NOTHING""",
            (
                session_id, task_key, parent, reason,
                f"ipc-session-{uuid.uuid4().hex[:16]}",
            ),
        )

    def heartbeat(self, assignment_id: str, owner: str, epoch: int) -> bool:
        with self.db.connect() as connection:
            return bool(connection.execute(
                """UPDATE competition_assignments a SET lease_expires_at=now()+interval '300 seconds'
                   FROM competition_challenges c,competition_runs r
                   WHERE a.id=%s AND a.lease_owner=%s AND a.epoch=%s
                   AND a.released_at IS NULL AND a.lease_expires_at>now()
                   AND c.id=a.challenge_id AND r.id=a.run_id AND r.status='running'
                   AND ((a.role<>'wp' AND c.deadline_at>now()) OR
                        (a.role='wp' AND a.wp_deadline_at>now())) RETURNING a.id""",
                (assignment_id, owner, epoch),
            ).fetchone())

    def recover_assignment(self, assignment_id: str, owner: str) -> dict:
        """Take over an expired lease without replacing the challenge session."""
        if not owner:
            raise ValueError("owner is required")
        with self.db.connect() as connection:
            self._lock(connection, self._run_of_assignment(connection, assignment_id))
            row = connection.execute(
                """UPDATE competition_assignments a SET lease_owner=%s,epoch=epoch+1,
                   lease_expires_at=now()+interval '60 seconds'
                   FROM competition_challenges c,competition_runs r
                   WHERE a.id=%s AND a.released_at IS NULL AND a.lease_expires_at<=now()
                   AND c.id=a.challenge_id AND c.deadline_at>now()
                   AND r.id=a.run_id AND r.status='running' AND a.role<>'wp' RETURNING a.*""",
                (owner, assignment_id),
            ).fetchone()
            if row is None:
                raise CompetitionConflict("assignment is live, expired, or not resumable")
            self._sync_assignment_writer(connection, row)
            return row

    def release(self, assignment_id: str, owner: str, epoch: int) -> bool:
        with self.db.connect() as connection:
            row = connection.execute(
                """UPDATE competition_assignments SET released_at=now(),epoch=epoch+1
                   WHERE id=%s AND lease_owner=%s AND epoch=%s AND released_at IS NULL
                   RETURNING *""",
                (assignment_id, owner, epoch),
            ).fetchone()
            if row is None:
                return False
            self.note_assignment_releases(connection, [row])
            self._expire_assignment_writers(connection, [row["session_id"]])
            return True

    def restorable_seats(self, run_id: str) -> list[dict]:
        """Released solver seats of a run, newest first per challenge/role.

        A paused run releases every seat.  Resuming restores the original
        Member<->challenge pairing so each solver continues its own durable
        session instead of being scattered onto unfamiliar challenges.
        """
        with self.db.connect() as connection:
            return connection.execute(
                """SELECT DISTINCT ON (a.challenge_id, a.role) a.challenge_id, a.member, a.role
                     FROM competition_assignments a
                    WHERE a.run_id=%s AND a.released_at IS NOT NULL AND a.role<>'wp'
                    ORDER BY a.challenge_id, a.role DESC, a.id DESC""",
                (run_id,),
            ).fetchall()

    def assignments(self, run_id: str, *, active_only: bool = False) -> list[dict]:
        where = "AND a.released_at IS NULL" if active_only else ""
        with self.db.connect() as connection:
            return connection.execute(
                f"""SELECT a.* FROM competition_assignments a
                    WHERE a.run_id=%s {where} ORDER BY a.member,a.id""",
                (run_id,),
            ).fetchall()

    def release_expired_assignments(self, run_id: str) -> list[dict]:
        with self.db.connect() as connection:
            self._lock(connection, run_id)
            connection.execute(
                """UPDATE competition_wp_jobs w SET status=CASE WHEN w.attempts >= 5 THEN 'failed' ELSE 'deferred' END,
                   last_error='WP attempt exceeded the 10 minute seat deadline',
                   next_attempt_at=CASE WHEN w.attempts >= 5 THEN now() ELSE now()+interval '5 minutes' END
                   FROM competition_assignments a
                   WHERE a.run_id=%s AND a.role='wp' AND a.challenge_id=w.challenge_id
                   AND a.released_at IS NULL AND a.wp_deadline_at<=now()
                   AND w.status='running'""",
                (run_id,),
            )
            rows = connection.execute(
                """UPDATE competition_assignments a SET released_at=now(),epoch=epoch+1
                   FROM competition_challenges c
                   WHERE a.run_id=%s AND a.challenge_id=c.id AND a.released_at IS NULL
                   AND (a.lease_expires_at<=now() OR
                        (a.role<>'wp' AND c.deadline_at IS NOT NULL AND c.deadline_at<=now()) OR
                        (a.role='wp' AND a.wp_deadline_at<=now()))
                   RETURNING a.*""",
                (run_id,),
            ).fetchall()
            self._expire_assignment_writers(
                connection, [row["session_id"] for row in rows]
            )
            expired = connection.execute(
                """UPDATE competition_challenges SET state='expired'
                   WHERE id IN (SELECT challenge_id FROM competition_run_challenges WHERE run_id=%s)
                   AND deadline_at IS NOT NULL AND deadline_at<=now()
                   AND state NOT IN ('solved','cancelled','expired') RETURNING id""",
                (run_id,),
            ).fetchall()
            for challenge in expired:
                connection.execute(
                    """INSERT INTO competition_run_events(run_id,kind,payload)
                       VALUES (%s,'challenge.expired',%s)""",
                    (run_id, Jsonb({"challenge_id": challenge["id"]})),
                )
            return rows

    def recover_expired_assignments(self, run_id: str, owner: str) -> list[dict]:
        """Fence and take over solver seats left by a dead coordinator.

        Assignment leases are deliberately separate from the run lease.  A
        restarted coordinator must therefore reclaim an expired solver lease
        before the general expiry pass releases it; otherwise the persisted
        session and its five-hour deadline would be lost on every restart.
        WP leases are not reclaimed here because an expired WP attempt is
        converted to a deferred job by ``release_expired_assignments``.
        """
        if not owner:
            raise ValueError("assignment recovery owner is required")
        with self.db.connect() as connection:
            self._lock(connection, run_id)
            rows = connection.execute(
                """UPDATE competition_assignments a SET lease_owner=%s,
                   epoch=epoch+1,lease_expires_at=now()+interval '300 seconds'
                   FROM competition_challenges c,competition_runs r
                   WHERE a.run_id=%s AND a.released_at IS NULL
                   AND a.role<>'wp' AND a.lease_expires_at<=now()
                   AND c.id=a.challenge_id AND c.deadline_at>now()
                   AND r.id=a.run_id AND r.status='running'
                   RETURNING a.*""",
                (owner, run_id),
            ).fetchall()
            for row in rows:
                self._sync_assignment_writer(connection, row)
            return rows

    def release_run_assignments(self, run_id: str) -> list[dict]:
        with self.db.connect() as connection:
            self._lock(connection, run_id)
            rows = connection.execute(
                """UPDATE competition_assignments SET released_at=now(),epoch=epoch+1
                   WHERE run_id=%s AND released_at IS NULL RETURNING *""",
                (run_id,),
            ).fetchall()
            self._expire_assignment_writers(
                connection, [row["session_id"] for row in rows]
            )
            return rows

    def release_challenge_assignments(self, run_id: str, challenge_id: str) -> list[dict]:
        """Release the seats of one challenge only.

        Parking needs this: the run keeps going, so the run-wide release would
        take the other seats with it, but a parked challenge must not keep a
        Member that can no longer write to it.
        """

        with self.db.connect() as connection:
            self._lock(connection, run_id)
            rows = connection.execute(
                """UPDATE competition_assignments SET released_at=now(),epoch=epoch+1
                   WHERE run_id=%s AND challenge_id=%s AND released_at IS NULL
                   RETURNING *""",
                (run_id, challenge_id),
            ).fetchall()
            self._expire_assignment_writers(
                connection, [row["session_id"] for row in rows]
            )
            self.note_assignment_releases(connection, rows)
            return rows

    def renew_assignment_writer(
        self, assignment: dict, *, seconds: int = WRITER_LEASE_SECONDS
    ) -> bool:
        """Let the worker holding a seat prove it is still making progress.

        This is the half of the watchdog the coordinator cannot fake.  The
        coordinator renewing the assignment only proves the coordinator is
        alive; a Member calling this proves the Member's own loop is still
        turning, which is the signal ``heartbeat_run_assignments`` gates on.

        Renewal is refused once the seat is gone (released, expired, or taken
        over at a newer epoch) so a stuck worker cannot keep a dead seat warm.
        """
        with self.db.connect() as connection:
            live = connection.execute(
                """SELECT 1 FROM competition_assignments
                   WHERE id=%s AND session_id=%s AND lease_owner=%s AND epoch=%s
                   AND released_at IS NULL AND lease_expires_at>now()""",
                (
                    assignment["id"], assignment["session_id"],
                    assignment["lease_owner"], assignment["epoch"],
                ),
            ).fetchone()
            if live is None:
                return False
            return bool(connection.execute(
                """UPDATE agent_session_writers
                   SET lease_expires_at=now()+(%s*interval '1 second'),
                       last_renewed_at=now()
                   WHERE session_id=%s AND owner=%s AND epoch=%s
                   RETURNING session_id""",
                (
                    max(1, seconds), assignment["session_id"],
                    assignment["lease_owner"], assignment["epoch"],
                ),
            ).fetchone())

    def agent_session_writer(self, session_id: str) -> dict | None:
        """Read the liveness row backing a seat, for the watchdog and tests."""
        with self.db.connect() as connection:
            return connection.execute(
                "SELECT * FROM agent_session_writers WHERE session_id=%s",
                (session_id,),
            ).fetchone()

    def heartbeat_run_assignments(self, run_id: str, owner: str) -> int:
        """Renew only the seats whose worker has recently proved it is alive.

        The unconditional version renewed every seat this coordinator owned,
        which is why a worker that had silently stopped could hold a challenge
        for its full deadline: the renewal proved the coordinator was ticking,
        not that any work was happening.  Gating on the worker's own writer
        lease makes a renewal mean "a Member is still turning".

        Two deliberate leniencies, because wrongly declaring a live seat dead
        is far worse than renewing a dead one for one more interval:

        * A seat with no writer row is still renewed.  Rows are created by
          ``assign`` and backfilled by migration ``20260929_0009``, so absence
          means a shape this code does not model, not a dead worker.
        * A seat whose writer row is at a different owner/epoch is still
          renewed.  That is a handoff in progress, not a stall.

        Detecting and acting on a stalled worker is the watchdog's job (P5c);
        this only declines to prop up seats it can positively see are stalled.
        """
        with self.db.connect() as connection:
            cursor = connection.execute(
                """UPDATE competition_assignments a
                   SET lease_expires_at=now()+interval '300 seconds'
                   WHERE a.run_id=%s AND a.lease_owner=%s AND a.released_at IS NULL
                   AND NOT EXISTS (
                     SELECT 1 FROM agent_session_writers w
                     WHERE w.session_id=a.session_id
                     AND w.worker_kind='competition-assignment'
                     AND w.owner=a.lease_owner AND w.epoch=a.epoch
                     AND w.lease_expires_at<=now())""",
                (run_id, owner),
            )
            return cursor.rowcount

    def stalled_run_assignments(self, run_id: str) -> list[dict]:
        """List seats whose worker has stopped renewing its own lease.

        The complement of ``heartbeat_run_assignments``: these are exactly the
        seats it refused to renew, surfaced so the coordinator can report or
        act on them instead of letting them silently expire.
        """
        with self.db.connect() as connection:
            return connection.execute(
                """SELECT a.*, w.last_renewed_at, w.lease_expires_at AS writer_expires_at
                   FROM competition_assignments a
                   JOIN agent_session_writers w ON w.session_id=a.session_id
                   WHERE a.run_id=%s AND a.released_at IS NULL
                   AND w.worker_kind='competition-assignment'
                   AND w.owner=a.lease_owner AND w.epoch=a.epoch
                   AND w.lease_expires_at<=now()
                   ORDER BY w.lease_expires_at""",
                (run_id,),
            ).fetchall()

    def handoff_assignment(
        self, assignment_id: str, member: str, owner: str,
        *, require_stalled: bool = True,
    ) -> dict:
        """Give a stalled seat to another Member without losing the transcript.

        **The thing that is easy to get wrong here.** Competition writes are
        fenced by the *assignment* lease (``lease_owner``/``epoch``), while the
        generic agent handoff moves the *writer* row. Advancing only one leaves
        the incoming Member unable to append a single event - it holds one
        fence and is rejected by the other. Both move in this one transaction.

        The session id is deliberately preserved: the point of a handoff rather
        than a reassignment is that the new Member inherits every finding the
        previous one recorded.

        ``require_stalled`` guards against taking a seat away from a worker
        that is still proving itself alive; a deliberate handoff passes False.
        """
        if member not in MEMBER_NAMES:
            raise ValueError(f"unknown Member: {member}")
        if not owner:
            raise ValueError("handoff owner is required")
        with self.db.connect() as connection:
            run_id = self._run_of_assignment(connection, assignment_id)
            self._lock(connection, run_id)
            current = connection.execute(
                """SELECT a.* FROM competition_assignments a
                   JOIN competition_challenges c ON c.id=a.challenge_id
                   JOIN competition_runs r ON r.id=a.run_id
                   WHERE a.id=%s AND a.released_at IS NULL AND a.role<>'wp'
                   AND r.status='running' AND c.deadline_at>now()
                   FOR UPDATE OF a""",
                (assignment_id,),
            ).fetchone()
            if current is None:
                raise CompetitionConflict(
                    "assignment is released, expired, or not handoff-eligible"
                )
            if require_stalled:
                live = connection.execute(
                    """SELECT 1 FROM agent_session_writers
                       WHERE session_id=%s AND owner=%s AND epoch=%s
                       AND lease_expires_at>now()""",
                    (current["session_id"], current["lease_owner"], current["epoch"]),
                ).fetchone()
                if live:
                    raise CompetitionConflict(
                        "current worker lease is still live; refusing to take the seat"
                    )
            if member != current["member"] and connection.execute(
                """SELECT 1 FROM competition_assignments
                   WHERE member=%s AND released_at IS NULL AND id<>%s""",
                (member, assignment_id),
            ).fetchone():
                raise CompetitionConflict("Member is already occupied")
            row = connection.execute(
                """UPDATE competition_assignments
                   SET member=%s,lease_owner=%s,epoch=epoch+1,
                       lease_expires_at=now()+interval '60 seconds'
                   WHERE id=%s RETURNING *""",
                (member, owner, assignment_id),
            ).fetchone()
            self._sync_assignment_writer(connection, row)
            self._append_locked_event(
                connection,
                row["session_id"],
                f"handoff:{row['epoch']}",
                "handoff",
                {
                    "previous_member": current["member"],
                    "member": member,
                    "previous_owner": current["lease_owner"],
                    "owner": owner,
                    "epoch": row["epoch"],
                    "reason": "member_handoff",
                },
            )
            return row

    def find_assignment(self, run_id: str, challenge_id: str, member: str) -> dict | None:
        with self.db.connect() as connection:
            return connection.execute(
                """SELECT * FROM competition_assignments
                   WHERE run_id=%s AND challenge_id=%s AND member=%s AND released_at IS NULL""",
                (run_id, challenge_id, member),
            ).fetchone()

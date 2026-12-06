from __future__ import annotations

from typing import Any

from psycopg.types.json import Jsonb

from backend.competition.repositories.support import (
    CompetitionConflict,
)


class SessionRepositoryMixin:
    """Durable transcript, turn usage, checkpoints and session health.

    Uses the facade-owned state and locks; do not instantiate separately.
    """

    def append_event(self, session_id: str, event_key: str, kind: str, payload: dict[str, Any],
                     *, assignment_id: str, owner: str, epoch: int) -> dict:
        """Append to the unified transcript, fenced by the solver assignment.

        The assignment lease stays the authority here because it encodes rules
        ``agent_session_writers`` does not know about (run status, challenge and
        WP deadlines).  The event itself lands in ``agent_events`` so a single
        projection serves Ops and competition alike.
        """
        with self.db.connect() as connection:
            assignment = connection.execute(
                """SELECT a.id FROM competition_assignments a
                   JOIN competition_challenges c ON c.id=a.challenge_id
                   JOIN competition_runs r ON r.id=a.run_id
                   WHERE a.id=%s AND a.session_id=%s AND a.lease_owner=%s AND a.epoch=%s
                   AND a.released_at IS NULL AND a.lease_expires_at>now() AND r.status='running'
                   AND ((a.role<>'wp' AND c.deadline_at>now()) OR
                        (a.role='wp' AND a.wp_deadline_at>now())) FOR UPDATE OF a""",
                (assignment_id, session_id, owner, epoch),
            ).fetchone()
            if not assignment:
                raise CompetitionConflict("session writer lost its lease")
            session = connection.execute(
                "SELECT next_sequence FROM agent_sessions WHERE id=%s FOR UPDATE", (session_id,),
            ).fetchone()
            if session is None:
                raise CompetitionConflict("session has no agent transcript")
            existing = connection.execute(
                "SELECT * FROM agent_events WHERE session_id=%s AND event_key=%s",
                (session_id, event_key),
            ).fetchone()
            if existing:
                if existing["kind"] != kind or existing["payload"] != payload:
                    raise CompetitionConflict("event key reused with different content")
                return existing
            row = connection.execute(
                """INSERT INTO agent_events (session_id,sequence,event_key,kind,payload)
                   VALUES (%s,%s,%s,%s,%s) RETURNING *""",
                (session_id, session["next_sequence"], event_key, kind, Jsonb(payload)),
            ).fetchone()
            connection.execute(
                "UPDATE agent_sessions SET next_sequence=next_sequence+1,updated_at=now() WHERE id=%s",
                (session_id,),
            )
            return row

    def events(self, session_id: str, after: int = 0, limit: int = 200) -> list[dict]:
        with self.db.connect() as connection:
            return connection.execute(
                """SELECT * FROM agent_events WHERE session_id=%s AND sequence>%s
                   ORDER BY sequence LIMIT %s""", (session_id, max(0, after), max(1, min(limit, 500))),
            ).fetchall()

    def record_turn(
        self, assignment: dict, turn: int, status: str, *,
        usage: dict | None = None,
    ) -> dict:
        """Record a Member turn's lifecycle and token usage in ``agent_turns``.

        Competition previously wrote no turn rows at all, which left the token
        calibration loop without the provider's own ``prompt_tokens`` and left
        the watchdog without a per-turn timestamp to reason about.  Both now
        read the same table for Ops and competition seats.

        Unlike the transcript, this is bookkeeping: a lost lease is recorded as
        an unfenced row rather than raising, because losing usage accounting
        must never fail a turn whose work already happened.
        """
        if status not in {"running", "completed", "cancelled", "failed", "truncated"}:
            raise CompetitionConflict(f"unknown turn status: {status}")
        counts = usage or {}
        with self.db.connect() as connection:
            connection.execute(
                """INSERT INTO agent_turns (session_id,turn,owner,epoch,status)
                   VALUES (%s,%s,%s,%s,'running')
                   ON CONFLICT (session_id,turn) DO NOTHING""",
                (
                    assignment["session_id"], turn,
                    assignment["lease_owner"], assignment["epoch"],
                ),
            )
            return connection.execute(
                """UPDATE agent_turns SET status=%s,
                       prompt_tokens=COALESCE(%s,prompt_tokens),
                       output_tokens=COALESCE(%s,output_tokens),
                       reasoning_tokens=COALESCE(%s,reasoning_tokens),
                       finished_at=CASE WHEN %s='running' THEN NULL ELSE now() END
                   WHERE session_id=%s AND turn=%s RETURNING *""",
                (
                    status,
                    counts.get("prompt_tokens"),
                    counts.get("output_tokens"),
                    counts.get("reasoning_tokens"),
                    status,
                    assignment["session_id"],
                    turn,
                ),
            ).fetchone()

    def save_token_budget(self, session_id: str, budget: dict) -> None:
        with self.db.connect() as connection:
            connection.execute(
                "UPDATE agent_sessions SET token_budget=%s,updated_at=now() WHERE id=%s",
                (Jsonb(budget), session_id),
            )

    def save_checkpoint(self, assignment: dict, checkpoint: dict) -> None:
        with self.db.connect() as connection:
            row = connection.execute(
                """UPDATE agent_sessions s SET checkpoint=%s,updated_at=now()
                   FROM competition_assignments a
                   WHERE a.id=%s AND a.session_id=s.id AND a.lease_owner=%s AND a.epoch=%s
                   AND a.lease_expires_at>now() AND a.released_at IS NULL RETURNING s.id""",
                (Jsonb(checkpoint), assignment["id"], assignment["lease_owner"], assignment["epoch"]),
            ).fetchone()
            if not row:
                raise CompetitionConflict("checkpoint writer lost its lease")

    def session(self, session_id: str) -> dict:
        """Return the durable session, merged with its competition identity.

        Callers want both the transcript state (now on ``agent_sessions``) and
        the run/challenge/member identity that only the legacy row carries.
        """
        with self.db.connect() as connection:
            row = connection.execute(
                """SELECT a.*, c.run_id, c.challenge_id, c.member
                   FROM agent_sessions a
                   LEFT JOIN competition_sessions c ON c.id=a.id
                   WHERE a.id=%s""",
                (session_id,),
            ).fetchone()
            if not row:
                raise KeyError(session_id)
            return row

    @staticmethod
    def _append_locked_event(
        connection, session_id: str, event_key: str, kind: str, payload: dict
    ) -> None:
        """Append to the transcript inside a transaction that already holds it.

        Used by handoff, which must record the transition in the same
        transaction that moves the fences; going through ``append_event`` would
        deadlock on its own lease check and would be fenced by the lease it is
        in the middle of changing.
        """
        session = connection.execute(
            "SELECT next_sequence FROM agent_sessions WHERE id=%s FOR UPDATE",
            (session_id,),
        ).fetchone()
        if session is None:
            return
        if connection.execute(
            "SELECT 1 FROM agent_events WHERE session_id=%s AND event_key=%s",
            (session_id, event_key),
        ).fetchone():
            return
        connection.execute(
            """INSERT INTO agent_events (session_id,sequence,event_key,kind,payload)
               VALUES (%s,%s,%s,%s,%s)""",
            (session_id, session["next_sequence"], event_key, kind, Jsonb(payload)),
        )
        connection.execute(
            "UPDATE agent_sessions SET next_sequence=next_sequence+1,updated_at=now() WHERE id=%s",
            (session_id,),
        )

    def session_health(self, session_id: str) -> dict | None:
        with self.db.connect() as connection:
            return connection.execute(
                "SELECT * FROM agent_session_health WHERE session_id=%s",
                (session_id,),
            ).fetchone()

    def run_session_health(self, run_id: str) -> list[dict]:
        """Health for every live seat in a run, quietest first.

        One query rather than one per seat: the list view and the watchdog both
        need "which session most needs attention" and neither should pay N+1.
        """
        with self.db.connect() as connection:
            return connection.execute(
                """SELECT h.*, a.id AS assignment_id, a.member, a.role,
                          a.challenge_id, a.lease_owner, a.epoch AS assignment_epoch
                   FROM competition_assignments a
                   JOIN agent_session_health h ON h.session_id=a.session_id
                   WHERE a.run_id=%s AND a.released_at IS NULL
                   ORDER BY h.quiet_seconds DESC, a.id""",
                (run_id,),
            ).fetchall()

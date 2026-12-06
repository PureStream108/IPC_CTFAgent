from __future__ import annotations

from psycopg.types.json import Jsonb

from backend.competition.repositories.support import (
    SERVICE_MEMBER_ID,
    CompetitionConflict,
)


class MessageRepositoryMixin:
    """Authorized durable collaboration, sequence replay and cursor acknowledgements.

    Uses the facade-owned state and locks; do not instantiate separately.
    """

    def authorize_message(self, message, *, connection=None) -> bool:
        data = message.model_dump(mode="json") if hasattr(message, "model_dump") else dict(message)
        if data.get("protocol_version") != 1:
            return False
        if connection is None:
            with self.db.connect() as conn:
                return self.authorize_message(data, connection=conn)
        if not data.get("run_id"):
            from backend.competition.collaboration import participants
            pid = data.get("project_id")
            if not pid or data.get("challenge_id") != pid:
                return False
            live = participants(connection, pid)
            receiver = next((p for p in live if not p.get("run_id") and p["member"] == data.get("receiver_member_id") and p["session_id"] == data.get("receiver_session_id")), None)
            if receiver is None:
                return False
            if data.get("sender_member_id") == SERVICE_MEMBER_ID:
                return data.get("message_type") == "recon"
            return any(p["member"] == data.get("sender_member_id") and p["session_id"] == data.get("sender_session_id") and p["epoch"] == data.get("lease_epoch") for p in live)
        receiver = connection.execute(
            """SELECT 1 FROM competition_assignments
               WHERE run_id=%s AND challenge_id=%s AND member=%s AND session_id=%s
               AND released_at IS NULL AND lease_expires_at>now()""",
            (
                data.get("run_id"), data.get("challenge_id"),
                data.get("receiver_member_id"), data.get("receiver_session_id"),
            ),
        ).fetchone()
        if not receiver:
            return False
        if data.get("sender_member_id") == SERVICE_MEMBER_ID:
            return data.get("message_type") == "recon"
        sender = connection.execute(
            """SELECT 1 FROM competition_assignments
               WHERE run_id=%s AND challenge_id=%s AND member=%s AND session_id=%s
               AND epoch=%s AND released_at IS NULL AND lease_expires_at>now()""",
            (
                data.get("run_id"), data.get("challenge_id"),
                data.get("sender_member_id"), data.get("sender_session_id"),
                data.get("lease_epoch"),
            ),
        ).fetchone()
        return bool(sender)

    def claim_message(self, message) -> dict | None:
        data = message.model_dump(mode="json") if hasattr(message, "model_dump") else dict(message)
        if not self.authorize_message(data):
            raise CompetitionConflict("message session or lease is not active")
        with self.db.connect() as connection:
            existing = self._message_row(connection, data)
            if existing is None:
                inserted = connection.execute(
                    """INSERT INTO competition_messages
                       (run_id,challenge_id,request_id,envelope,status)
                       VALUES (%s,%s,%s,%s,'running')
                       ON CONFLICT (run_id,request_id) DO NOTHING
                       RETURNING sequence""",
                    (data["run_id"], data["challenge_id"], data["request_id"], Jsonb(data)),
                ).fetchone()
                if inserted is not None:
                    return None
                existing = self._message_row(connection, data)
            if existing is None:
                raise CompetitionConflict("message row disappeared during claim")
            if existing["envelope"] != data:
                raise CompetitionConflict("request id reused with a different message")
            if existing["status"] == "done":
                return existing["result"]
            return {"status": "in_progress", "request_id": data["request_id"]}

    @staticmethod
    def _message_row(connection, data: dict) -> dict | None:
        return connection.execute(
            """SELECT sequence,envelope,status,result,created_at
               FROM competition_messages
               WHERE run_id=%s AND request_id=%s FOR UPDATE""",
            (data["run_id"], data["request_id"]),
        ).fetchone()

    def persist_recon_message(self, message) -> dict:
        """Persist then notify; project and competition mail share this transaction."""
        data = message.model_dump(mode="json") if hasattr(message, "model_dump") else dict(message)
        with self.db.connect() as connection:
            if not self.authorize_message(data, connection=connection):
                raise CompetitionConflict("message session or lease is not active")
            return persist_async(connection, data)

    def finish_message(self, message, result: dict) -> None:
        data = message.model_dump(mode="json") if hasattr(message, "model_dump") else dict(message)
        with self.db.connect() as connection:
            row = connection.execute(
                """UPDATE competition_messages SET status='done',result=%s
                   WHERE run_id=%s AND request_id=%s AND status='running'
                   RETURNING sequence""",
                (Jsonb(result), data["run_id"], data["request_id"]),
            ).fetchone()
            if row is None:
                existing = connection.execute(
                    """SELECT result FROM competition_messages
                       WHERE run_id=%s AND request_id=%s AND status='done'""",
                    (data["run_id"], data["request_id"]),
                ).fetchone()
                if not existing or existing["result"] != result:
                    raise CompetitionConflict("message is not owned by this execution")

    def replay_messages(
        self, session_id: str, *, after: int | None = None, limit: int = 500
    ) -> list[dict]:
        with self.db.connect() as connection:
            if after is None:
                cursor = connection.execute(
                    "SELECT sequence FROM competition_message_cursors WHERE session_id=%s",
                    (session_id,),
                ).fetchone()
                after = cursor["sequence"] if cursor else 0
            return connection.execute(
                """SELECT sequence,envelope,status,result,created_at
                   FROM competition_messages
                   WHERE envelope->>'receiver_session_id'=%s AND sequence>%s
                   ORDER BY sequence LIMIT %s""",
                (session_id, max(0, after), max(1, min(limit, 1000))),
            ).fetchall()

    def advance_message_cursor(self, session_id: str, sequence: int) -> int:
        if sequence < 0:
            raise ValueError("message cursor cannot be negative")
        with self.db.connect() as connection:
            if not connection.execute(
                "SELECT 1 FROM competition_sessions WHERE id=%s UNION ALL SELECT 1 FROM member_message_sessions WHERE session_id=%s", (session_id, session_id),
            ).fetchone():
                raise KeyError(session_id)
            maximum = connection.execute(
                """SELECT COALESCE(max(sequence),0) AS value FROM competition_messages
                   WHERE envelope->>'receiver_session_id'=%s""",
                (session_id,),
            ).fetchone()["value"]
            if sequence > maximum:
                raise CompetitionConflict("cursor cannot pass the last persisted message")
            row = connection.execute(
                """INSERT INTO competition_message_cursors (session_id,sequence)
                   VALUES (%s,%s) ON CONFLICT (session_id) DO UPDATE
                   SET sequence=GREATEST(competition_message_cursors.sequence,EXCLUDED.sequence)
                   RETURNING sequence""",
                (session_id, sequence),
            ).fetchone()
            return row["sequence"]

    def message_cursor(self, session_id: str) -> int:
        with self.db.connect() as connection:
            row = connection.execute(
                "SELECT sequence FROM competition_message_cursors WHERE session_id=%s",
                (session_id,),
            ).fetchone()
            return int(row["sequence"]) if row else 0

    def message_fragment(self, session_id: str, sequence: int, offset: int | None = None) -> int:
        """Checkpoint a large message without acknowledging its unfinished suffix."""
        with self.db.connect() as conn:
            if offset is None:
                row = conn.execute("SELECT fragment_sequence,fragment_offset FROM competition_message_cursors WHERE session_id=%s", (session_id,)).fetchone()
                return int(row["fragment_offset"]) if row and row["fragment_sequence"] == sequence else 0
            conn.execute(
                """INSERT INTO competition_message_cursors(session_id,sequence,fragment_sequence,fragment_offset)
                   VALUES(%s,0,%s,%s) ON CONFLICT(session_id) DO UPDATE
                   SET fragment_sequence=EXCLUDED.fragment_sequence,fragment_offset=EXCLUDED.fragment_offset""",
                (session_id, sequence, offset),
            )
            return offset

    def undelivered_messages(self, run_id: str, *, older_than_seconds: int) -> list[dict]:
        """Recon that landed but whose receiver cursor never advanced past it.

        A receiver session consumes recon by calling ``advance_message_cursor``;
        until it does, the message sits in ``competition_messages`` ahead of the
        cursor.  This surfaces every such message older than the grace period so
        the coordinator can degrade it into durable blackboard facts rather than
        leaving a teammate's finding stranded in a queue no live session drains.

        The receiver must still be a live seat: a message addressed to a session
        that was handed off or released is not "undelivered", it is obsolete, and
        re-injecting it would resurrect stale direction.
        """
        with self.db.connect() as connection:
            return connection.execute(
                """SELECT m.sequence, m.challenge_id, m.envelope, m.created_at,
                          a.member AS receiver_member, a.session_id AS receiver_session_id
                     FROM competition_messages m
                     LEFT JOIN competition_message_cursors cur
                       ON cur.session_id=(m.envelope->>'receiver_session_id')
                     JOIN competition_assignments a
                       ON a.session_id=(m.envelope->>'receiver_session_id')
                      AND a.run_id=m.run_id AND a.released_at IS NULL
                    WHERE m.run_id=%s
                      AND m.sequence>COALESCE(cur.sequence,0)
                      AND m.created_at < now() - make_interval(secs => %s)
                    ORDER BY m.sequence""",
                (run_id, max(0, older_than_seconds)),
            ).fetchall()


def persist_async(connection, data: dict) -> dict:
    """Shared idempotent inbox append. Serialize allocation per receiver before commit.

    BIGSERIAL alone is not commit order: a delayed lower sequence must not arrive
    after a reader acknowledged a higher sequence. The receiver lock prevents it.
    The caller validates the scope, or has just resolved authoritative participants.
    """
    from backend.competition.transport import Envelope, encode
    data = Envelope.model_validate(data).model_dump(mode="json")
    encode(data)
    if data["message_type"] not in {"recon", "status", "context", "cancel", "result"}:
        raise CompetitionConflict("message type is not asynchronous")
    connection.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ("mail:" + data["receiver_session_id"],))
    run_id = data.get("run_id") or None
    project_id = data.get("project_id")
    existing = connection.execute(
        "SELECT sequence,envelope,status,result,created_at FROM competition_messages WHERE run_id IS NOT DISTINCT FROM %s AND request_id=%s AND (run_id IS NOT NULL OR project_id=%s) FOR UPDATE",
        (run_id, data["request_id"], project_id),
    ).fetchone()
    if existing is None:
        return connection.execute(
            """INSERT INTO competition_messages(run_id,challenge_id,project_id,request_id,envelope,status,result)
               VALUES(%s,%s,%s,%s,%s,'done',%s) RETURNING sequence,envelope,status,result,created_at""",
            (run_id, data["challenge_id"] if run_id else None, project_id, data["request_id"], Jsonb(data), Jsonb(data["payload"])),
        ).fetchone()
    def stable(value):
        return {k: v for k,v in value.items() if k not in {"sequence", "created_at", "deadline_at"} and not (k == "project_id" and v is None)}
    if stable(existing["envelope"]) != stable(data):
        raise CompetitionConflict("request id reused with a different message")
    if existing["status"] != "done":
        raise CompetitionConflict("message is still owned by a synchronous execution")
    return existing

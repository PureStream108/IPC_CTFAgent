"""Project addressing for the competition durable mailbox and subscriber."""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone

from backend.competition.repositories.support import SERVICE_MEMBER_ID
from backend.competition.transport import Envelope


def participants(conn, project_id: str) -> list[dict]:
    seats = conn.execute(
        """SELECT a.member,a.session_id,a.epoch,a.run_id,a.challenge_id
           FROM competition_assignments a JOIN competition_challenges c ON c.id=a.challenge_id
           JOIN competition_runs r ON r.id=a.run_id
           WHERE c.project_id=%s AND a.role<>'wp' AND a.released_at IS NULL
           AND a.lease_expires_at>now() AND r.status IN ('running','paused','draining')""",
        (project_id,),
    ).fetchall()
    if seats:
        return seats
    if conn.execute(
        """SELECT 1 FROM competition_challenges c
           JOIN competition_run_challenges rc ON rc.challenge_id=c.id
           JOIN competition_runs r ON r.id=rc.run_id
           WHERE c.project_id=%s AND r.status IN ('running','paused','draining') LIMIT 1""",
        (project_id,),
    ).fetchone():
        return []  # An expired competition seat cannot fall back to an old project lease.
    return conn.execute(
        """SELECT m.member,m.session_id,m.writer_epoch AS epoch,NULL AS run_id,m.project_id AS challenge_id
           FROM member_message_sessions m
           JOIN agent_sessions s ON s.id=m.session_id AND s.state='active'
           JOIN agent_session_writers w ON w.session_id=m.session_id AND w.owner=m.owner
             AND w.epoch=m.writer_epoch AND w.lease_expires_at>now()
           JOIN intents i ON i.project_id=m.project_id AND i.id=m.intent_id
             AND i.worker=m.member AND i.lease_owner=m.owner AND i.lease_token=m.lease_token
             AND i.lease_expires_at>now() AND i.to_fact_id IS NULL AND i.concluded_at IS NULL
           JOIN projects p ON p.id=m.project_id AND p.status IN ('created','running')
             AND p.runtime_phase<>'parked'
           WHERE m.project_id=%s""",
        (project_id,),
    ).fetchall()


def envelope(project_id, sender, receiver, payload, event_id, *, system=False):
    now = datetime.now(timezone.utc)
    request = hashlib.sha256(
        f"{project_id}:{event_id}:{receiver['session_id']}".encode()
    ).hexdigest()
    return Envelope(
        run_id=receiver.get("run_id") or "",
        challenge_id=receiver["challenge_id"],
        project_id=None if receiver.get("run_id") else project_id,
        sender_member_id=SERVICE_MEMBER_ID if system else sender["member"],
        receiver_member_id=receiver["member"],
        sender_session_id=SERVICE_MEMBER_ID if system else sender["session_id"],
        receiver_session_id=receiver["session_id"],
        request_id=request,
        correlation_id=event_id[:128],
        lease_epoch=1 if system else sender["epoch"],
        created_at=now,
        deadline_at=now + timedelta(days=30),
        message_type="recon",
        payload=payload,
    )


def publish_to_project(
    conn,
    project_id,
    payload,
    *,
    event_id,
    source=None,
    receiver=None,
    sender_session_id=None,
    exclude=None,
):
    """Write within the caller's transaction; every recipient uses one inbox."""
    from backend.competition.repositories.messages import persist_async

    live = participants(conn, project_id)
    sender = next(
        (
            p
            for p in live
            if p["member"] == source
            and (not sender_session_id or p["session_id"] == sender_session_id)
        ),
        None,
    )
    if source is not None and sender is None:
        raise ValueError("sender session or intent lease is not active")
    receipts = []
    for target in sorted(live, key=lambda item: item["session_id"]):
        if (
            source == target["member"]
            or exclude == target["member"]
            or (receiver and target["member"] != receiver)
        ):
            continue
        message = envelope(
            project_id, sender, target, payload, event_id, system=source is None
        )
        row = persist_async(conn, message.model_dump(mode="json"))
        receipts.append(
            {
                "request_id": message.request_id,
                "receiver": target["member"],
                "sequence": row["sequence"],
            }
        )
    return receipts


def board_payload(record: dict, sequence: int) -> dict:
    data = record.get("data") or {}
    review = (data.get("reviews") or [{}])[-1]
    summary = "；".join(
        str(data[k])[:500]
        for k in (
            "title",
            "value",
            "description",
            "vulnerability",
            "summary",
            "note",
            "test",
            "deliverable",
            "scope",
        )
        if data.get(k)
    )[:1400]
    return {
        "kind": "board_change",
        "record_id": record["id"],
        "record_kind": record["kind"],
        "revision": record["revision"],
        "board_sequence": sequence,
        "state": record["state"],
        "summary": summary,
        "evidence_ids": list(
            dict.fromkeys(
                [*(data.get("evidence_ids") or []), *(review.get("evidence_ids") or [])]
            )
        )[:30],
        "review": {
            "outcome": review.get("outcome"),
            "note": str(review.get("note") or "")[:600],
            "member": (review.get("producer") or {}).get("member"),
        },
        "sha256": data.get("sha256"),
        "producer": data.get("producer") or {},
    }


def publish_board_change(conn, project_id, record, sequence, *, source_member=None):
    return publish_to_project(
        conn,
        project_id,
        board_payload(record, sequence),
        event_id=f"board:{sequence}:{record['id']}:{record['revision']}",
        exclude=source_member,
    )


def register_project_session(
    conn, *, project_id, member, intent_id, session_id, owner, epoch, lease_token
):
    """Bind a writer generation; seed current board state for a new reader."""
    conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (project_id,))
    previous = conn.execute(
        "SELECT session_id FROM member_message_sessions WHERE session_id=%s",
        (session_id,),
    ).fetchone()
    conn.execute(
        """INSERT INTO member_message_sessions(session_id,project_id,member,intent_id,owner,writer_epoch,lease_token)
           VALUES(%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(session_id) DO UPDATE
           SET owner=EXCLUDED.owner,writer_epoch=EXCLUDED.writer_epoch,lease_token=EXCLUDED.lease_token""",
        (session_id, project_id, member, intent_id, owner, epoch, lease_token),
    )
    if previous:
        return
    seed_board(conn, project_id, member)


def seed_board(conn, project_id, member):
    conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (project_id,))
    # Initial board snapshot and future deltas share request keys, avoiding a race.
    for record in conn.execute(
        "SELECT * FROM pentest_records WHERE project_id=%s ORDER BY created_at,id",
        (project_id,),
    ).fetchall():
        event = conn.execute(
            "SELECT max(sequence) AS seq FROM pentest_events WHERE project_id=%s AND record_id=%s AND revision=%s",
            (project_id, record["id"], record["revision"]),
        ).fetchone()
        if event and event["seq"]:
            publish_to_project(
                conn,
                project_id,
                board_payload(record, event["seq"]),
                receiver=member,
                event_id=f"board:{event['seq']}:{record['id']}:{record['revision']}",
            )

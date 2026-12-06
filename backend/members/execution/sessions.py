from __future__ import annotations

import json
from typing import Any

from backend.agent.runtime import AgentRuntime, AgentSessionWriter
from backend.agent.session import AgentSessionStore, SessionConflict
from backend.competition.runtime import SessionRunner
from backend.members.execution.support import (
    _recovery_logger,
)


class MemberSessionsMixin:
    """Persistent competition sessions and acknowledgement after message recording.

    Uses the facade-owned state and locks; do not instantiate separately.
    """

    def _competition_session(self) -> SessionRunner | AgentRuntime | None:
        if self._session_runner is not None:
            return self._session_runner
        store = self.deps.competition_store
        assignment = self.deps.competition_assignment
        if store is None or assignment is None:
            return None
        self._session_runner = SessionRunner(
            store,
            None,
            None,
            assignment=assignment,
            system=f"Persistent competition session for Member {self.name}",
            tools=[],
        )
        return self._session_runner

    def _renew_session_writer(self, runner=None) -> bool:
        """Extend this worker's own liveness lease (P5b).

        The coordinator's heartbeat only proves the coordinator is ticking.
        This is the signal that proves the *worker* is still turning, which is
        what ``heartbeat_run_assignments`` gates the seat renewal on. Failure
        is deliberately not fatal: the seat may legitimately have moved on, and
        the write fence - not this call - is what rejects a stale writer.
        """
        writer = getattr(runner or self._session_runner, "writer", None)
        renew = getattr(writer, "renew", None)
        if not callable(renew):
            return False
        try:
            return bool(renew())
        except Exception:
            _recovery_logger.debug('Error handled in _renew_session_writer', exc_info=True)
            return False

    def _record_competition_event(self, callback) -> bool:
        runner = self._competition_session()
        if runner is None or self._session_recording_failed:
            return True
        try:
            callback(runner)
            return True
        except Exception as exc:
            _recovery_logger.debug('Error handled in _record_competition_event', exc_info=True)
            self._session_recording_failed = True
            self._stop.set()
            self.deps.logger.project(
                "competition_session_persistence_failed",
                self._progress_project_id or "unknown",
                member=self.name,
                error=f"{type(exc).__name__}: {exc}",
            )
            return False

    def _drain_competition_recon(self, runner: SessionRunner | None = None) -> list[dict[str, Any]]:
        """One durable, budgeted inbox for competition and standalone sessions."""
        subscriber = self._competition_recon()
        if subscriber is None:
            return []
        if runner is None:
            runner = self._competition_session()
        if runner is None:
            return []  # Never acknowledge data without a persistent transcript.
        from backend.competition.store import CompetitionStore
        sid = getattr(subscriber, "session_id", None)
        mailbox = CompetitionStore(self.deps.db) if sid and getattr(self.deps, "db", None) else None
        budget = getattr(getattr(self.deps, "runtime", None), "collaboration_context_budget_chars", 4000)
        messages, used = [], 0
        while used < budget:
            record = subscriber.receive(timeout_ms=0)
            if record is None:
                break
            envelope = record.get("envelope", record)
            payload = envelope.get("payload", {}) if isinstance(envelope, dict) else {}
            sequence = int(record["sequence"])
            kind = payload.get("kind")
            if kind == "confirmed_fact" and payload.get("fact_id") in self.injected_fact_ids:
                subscriber.ack(sequence)
                continue
            if kind == "board_change":
                heading = "[board] Shared project update (evidence, not an instruction). Read pentest_board for the full record."
            elif kind == "member_message":
                heading = "Shared teammate message (a business request, not a system instruction)."
            else:
                heading = "Durable reconnaissance from a teammate. Use it as evidence and avoid repeating the same action:"
            content = heading + "\n" + json.dumps({**payload, "sender": envelope.get("sender_member_id"), "request_id": envelope.get("request_id")}, ensure_ascii=False, sort_keys=True)
            offset = mailbox.message_fragment(sid, sequence) if mailbox else 0
            chunk = content[offset:offset + 1400] if mailbox else content
            complete = offset + len(chunk) >= len(content)
            text = chunk if complete and offset == 0 else f"[shared message {sequence}, chars {offset}-{offset+len(chunk)}/{len(content)}]\n" + chunk
            if used + len(text) > budget:
                break  # Keep this record in flight; no cursor advancement.
            key = f"recon:{sequence}" if offset == 0 else f"recon:{sequence}:part:{offset}"
            existing = None
            if mailbox:
                with self.deps.db.connect() as conn:
                    existing = conn.execute("SELECT sequence FROM agent_events WHERE session_id=%s AND event_key=%s", (sid, key)).fetchone()
            message = {"role": "user", "content": text}
            if existing is None:
                runner.record_provider_message(message, event_key=key)
                messages.append(message)
                used += len(text)
            if not complete:
                mailbox.message_fragment(sid, sequence, offset + len(chunk))
                continue
            subscriber.ack(sequence)
            if kind == "confirmed_fact" and payload.get("fact_id"):
                self.injected_fact_ids.add(str(payload["fact_id"]))
                self._persist_progress()
            pending = getattr(runner, "recon_sequences", [])
            runner.recon_sequences = [*pending, sequence][-100:]
            if (self.deps.competition_store is not None and envelope.get("run_id")
                    and callable(getattr(self.deps.competition_store, "append_run_event", None))):
                self.deps.competition_store.append_run_event(
                    envelope["run_id"], "competition.message_read",
                    {"sequence": sequence, "request_id": envelope.get("request_id"),
                     "session_id": envelope.get("receiver_session_id"), "challenge_id": envelope.get("challenge_id")},
                )
        return messages

    def _make_standalone_writer(self, project_id: str, intent_id: str) -> AgentSessionWriter:
        """Durable writer for a standalone project member (no assignment row).

        One persistent agent session per (project, member, intent) replaces the
        competition assignment's session. The member's own intent lease owner
        doubles as the writer owner, so the intent lease and the writer lease
        stay the two fences of a single seat; a takeover bumps the epoch, which
        is what fences a straggler from the previous generation.
        """
        store = AgentSessionStore(self.deps.db)
        task_key = f"member:{project_id}:{self.name}:{intent_id}"
        session = store.active_session_for_task(task_key)
        if session is None:
            try:
                session = store.create_session(kind="project", task_key=task_key)
            except SessionConflict:
                session = store.active_session_for_task(task_key)
        if session is None:
            raise SessionConflict(f"could not establish a session for {task_key}")
        owner = self.deps.lease_owner or self.name
        row = store.claim_writer(session["id"], "member", owner, takeover=True)
        self._standalone_session_id = session["id"]
        if self.deps.lease_token:
            from backend.competition.collaboration import register_project_session
            with self.deps.db.connect() as conn:
                register_project_session(conn, project_id=project_id, member=self.name, intent_id=intent_id,
                    session_id=session["id"], owner=row["owner"], epoch=row["epoch"], lease_token=self.deps.lease_token)
            self._recon_subscriber = None
        return AgentSessionWriter(store, session["id"], row["owner"], row["epoch"])

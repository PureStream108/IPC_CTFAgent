from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from contextlib import suppress
from time import monotonic
from typing import Any

from backend.blackboard import edge_store, graph_store, node_store
from backend.core.curator import (
    CURATOR_ROLE,
    SUGILITE,
    SugiliteCurator,
    curator_scope,
    is_curator_project,
)
from backend.core.orchestration.support import (
    IntentLease,
    _recovery_logger,
)
from backend.members.base_member import MemberDeps
from backend.members.factory import create_member
from backend.sandbox.errors import SandboxStartupError


class MemberCoordinationMixin:
    """Member launch, collaboration callbacks and durable seat ownership.

    Uses the facade-owned state and locks; do not instantiate separately.
    """

    def _curator_sandbox(self, project_id: str, member: str):
        """Return the task sandbox that owns the job's output files."""
        try:
            return self.state.pool.get(project_id, member)
        except Exception:
            _recovery_logger.debug("curator sandbox unavailable", exc_info=True)
            return None

    def _ensure_curator(self, project_id: str) -> SugiliteCurator | None:
        with self._lock:
            existing = self._curators.get(project_id)
        if existing is not None:
            return existing
        if not curator_scope(self.state.db, project_id):
            return None
        dedicated_seat = is_curator_project(self.state.db, project_id)
        curator = None
        try:
            curator = SugiliteCurator(
                self.state.db,
                self.state.logger,
                self.state.config,
                project_id,
                sandbox_provider=self._curator_sandbox,
            )
            if dedicated_seat:
                with self.state.db.connect() as connection:
                    graph_store.add_agent(
                        connection, project_id, SUGILITE, CURATOR_ROLE, state="active"
                    )
                    connection.execute(
                        "UPDATE agents SET role=%s,state=%s WHERE project_id=%s AND name=%s",
                        (CURATOR_ROLE, "active", project_id, SUGILITE),
                    )
                    if not graph_store.link_exists(
                        connection, project_id, "diamond", SUGILITE, "curate"
                    ):
                        graph_store.add_link(
                            connection, project_id, "diamond", SUGILITE, "curate"
                        )
        except Exception as exc:
            _recovery_logger.debug("curator start failed", exc_info=True)
            if curator is not None:
                curator.close()
            self.state.logger.project(
                "curator_start_failed", project_id, member=SUGILITE,
                error=f"{type(exc).__name__}: {exc}",
            )
            return None
        with self._lock:
            raced = self._curators.get(project_id)
            if raced is not None:
                curator.close()
                return raced
            self._curators[project_id] = curator
        self.state.logger.project(
            "curator_started", project_id, member=SUGILITE, role=CURATOR_ROLE,
            dedicated_seat=dedicated_seat,
        )
        return curator

    def _dispose_curator(self, project_id: str, *, state: str = "idle") -> None:
        with self._lock:
            curator = self._curators.pop(project_id, None)
        if curator is not None:
            curator.close()
        if is_curator_project(self.state.db, project_id):
            with suppress(Exception), self.state.db.connect() as connection:
                graph_store.set_agent_state(connection, project_id, SUGILITE, state)

    def _tick_curators(self, summaries) -> None:
        """Let each project's Sugilite consume completed background jobs."""
        with self._lock:
            curators = list(getattr(self, "_curators", {}).items())
        active = {summary.id: summary for summary in summaries}
        for project_id, curator in curators:
            summary = active.get(project_id)
            if summary is None or str(summary.status) in {
                "solved", "completed", "stopped", "failed", "timeout", "infra_error"
            }:
                self._dispose_curator(
                    project_id,
                    state="done" if summary and str(summary.status) in {"solved", "completed"} else "idle",
                )
                continue
            try:
                curator.observe()
            except Exception:
                _recovery_logger.debug("curator tick failed", exc_info=True)

    def handle_report(self, project_id: str, report) -> None:
        if self.lifecycle.status(project_id) != "running":
            return
        receipts = self._publish_competition_recon(
            project_id,
            report.member,
            event_id=f"report:{report.id}",
            payload={
                "kind": "difficulty_report",
                "report": report.model_dump(mode="json")
                if hasattr(report, "model_dump") else str(report),
            },
        )
        self._broadcast_bump(project_id, report, delivered={item["receiver"] for item in receipts})
        if self._competition_project(project_id):
            return
        available_slots = max(
            0,
            self.state.config.runtime.max_members_per_report - self._project_running_future_count(project_id),
        )
        assignments = self.diamond.decide_reinforcements(
            project_id,
            report,
            available_slots=available_slots,
        )
        category = self._category(project_id)
        for a in assignments:
            try:
                self._launch_member(project_id, a.member, a.intent_id, category, a.is_initial)
            except SandboxStartupError as exc:
                self._mark_project_startup_failure(
                    project_id,
                    exc,
                    event="project_sandbox_start_failed",
                )
                return

    def _broadcast_bump(self, project_id: str, report, *, delivered=()) -> None:
        insights = self._format_report_bump(report)
        with self._lock:
            members = list(self._members.get(project_id, {}).values())
        bumped: list[str] = []
        for member in members:
            if member.name == report.member or member.name in delivered:
                continue
            member.bump(insights)
            bumped.append(member.name)
        if bumped:
            self.state.logger.project(
                "member_bump_broadcast",
                project_id,
                source=report.member,
                targets=bumped,
                difficulty=report.difficulty,
            )

    def _format_report_bump(self, report) -> str:
        parts = [
            f"{report.member} reports difficulty={report.difficulty}.",
            f"Progress: {report.progress}",
        ]
        if report.steps:
            parts.append("Tried:\n" + "\n".join(f"- {step}" for step in report.steps[:6]))
        if report.directions:
            parts.append("Suggested next directions:\n" + "\n".join(f"- {direction}" for direction in report.directions[:6]))
        if report.knowledge:
            parts.append("Knowledge/evidence: " + ", ".join(report.knowledge[:10]))
        parts.append("Use this to switch angle; avoid repeating the same action signature or exploit class.")
        return "\n\n".join(parts)

    def _publish_competition_recon(
        self,
        project_id: str,
        source_member: str,
        *,
        event_id: str,
        payload: dict[str, Any],
        receiver_member: str | None = None,
    ) -> list[dict]:
        """Bridge durable Member reports into the same-challenge PUB/SUB path."""
        from backend.competition.collaboration import publish_to_project

        data = dict(payload)
        sender_session = data.pop("_sender_session_id", None)
        data.pop("_request_id", None)
        with self.state.db.connect() as conn:
            receipts = publish_to_project(conn, project_id, data, event_id=event_id,
                                      source=source_member if receiver_member else None,
                                      exclude=source_member if not receiver_member else None,
                                      receiver=receiver_member, sender_session_id=sender_session)
        # Retain competition's live notifier after the common durable commit.
        # Notification failure cannot turn an already-persisted send into data loss.
        competition = getattr(self.state, "competition", None)
        publish = getattr(competition, "publish_recon", None)
        if receipts and callable(publish):
            from backend.competition.transport import Envelope
            with self.state.db.connect() as conn:
                rows = conn.execute("SELECT envelope FROM competition_messages WHERE sequence=ANY(%s) ORDER BY sequence",
                                    ([item["sequence"] for item in receipts],)).fetchall()
            for row in rows:
                try:
                    publish(Envelope.model_validate(row["envelope"]))
                except Exception:
                    _recovery_logger.debug("durable collaboration notification deferred to replay", exc_info=True)
        return receipts

    def _send_member_message(self, project_id: str, source: str, receiver: str, payload: dict) -> dict:
        identity = payload.get("_request_id") or payload
        event_id = "member:" + hashlib.sha256(json.dumps([project_id, source, receiver, identity], sort_keys=True).encode()).hexdigest()[:32]
        receipts = self._publish_competition_recon(project_id, source, event_id=event_id,
                                                   payload=payload, receiver_member=receiver)
        if not receipts:
            raise ValueError("recipient is not an active teammate on this challenge or message delivery is unavailable")
        return {"published": True, "receipts": receipts}

    def _broadcast_fact(self, project_id: str, fact_id: str, source_member: str | None) -> None:
        with self.state.db.connect() as conn:
            facts = {fact.id: fact.description for fact in node_store.list_facts(conn, project_id)}
        description = facts.get(fact_id)
        if not description:
            return
        receipts = self._publish_competition_recon(
            project_id,
            source_member,
            event_id=f"fact:{fact_id}:{hashlib.sha256(description.encode()).hexdigest()[:16]}",
            payload={
                "kind": "confirmed_fact",
                "fact_id": fact_id,
                "description": description,
                "source_member": source_member,
            },
        )
        delivered = {item["receiver"] for item in receipts}
        insight = (
            f"Confirmed fact {fact_id}"
            + (f" from {source_member}" if source_member else "")
            + f": {description}\n\n"
            "Treat this as shared graph state. Anchor follow-up work to this fact when relevant, "
            "and avoid re-running steps already covered by it."
        )
        with self._lock:
            members = list(self._members.get(project_id, {}).values())
        bumped: list[str] = []
        for member in members:
            if (source_member and member.name == source_member) or member.name in delivered:
                continue
            # Plan VI: a teammate fact is pushed as a structured delta and
            # rendered at the next turn boundary. Members without the delta
            # surface keep the legacy prose bump.
            note = getattr(member, "note_facts", None)
            if callable(note):
                note([{"id": fact_id, "description": description}])
            else:
                member.bump(insight)
            bumped.append(member.name)
        if bumped:
            self.state.logger.project(
                "member_fact_broadcast",
                project_id,
                source=source_member,
                fact=fact_id,
                targets=bumped,
            )

    def _member_config(self, name: str):
        for m in self.state.config.members:
            if m.name == name:
                return m
        return None

    def _competition_project(self, project_id: str) -> bool:
        try:
            with self.state.db.connect() as connection:
                return bool(connection.execute(
                    """SELECT 1 FROM competition_challenges c
                       JOIN competition_run_challenges rc ON rc.challenge_id=c.id
                       JOIN competition_runs r ON r.id=rc.run_id
                       WHERE c.project_id=%s AND r.status NOT IN ('finished','stopped')
                       LIMIT 1""",
                    (project_id,),
                ).fetchone())
        except Exception:
            _recovery_logger.debug('Error handled in _competition_project', exc_info=True)
            return False

    def _competition_running(self, project_id: str) -> bool:
        with self.state.db.connect() as connection:
            return bool(connection.execute(
                """SELECT 1 FROM competition_challenges c
                   JOIN competition_run_challenges rc ON rc.challenge_id=c.id
                   JOIN competition_runs r ON r.id=rc.run_id
                   WHERE c.project_id=%s AND r.status='running' LIMIT 1""",
                (project_id,),
            ).fetchone())

    def _competition_members(self, project_id: str) -> set[str] | None:
        """Return durable seats for a competition project, if one exists."""
        try:
            with self.state.db.connect() as connection:
                rows = connection.execute(
                    """SELECT DISTINCT a.member
                       FROM competition_assignments a
                       JOIN competition_challenges c ON c.id=a.challenge_id
                       JOIN competition_runs r ON r.id=a.run_id
                       WHERE c.project_id=%s AND a.role<>'wp'
                         AND a.released_at IS NULL
                         AND r.status NOT IN ('finished','stopped')""",
                    (project_id,),
                ).fetchall()
            return {row["member"] for row in rows}
        except Exception:
            _recovery_logger.debug('Error handled in _competition_members', exc_info=True)
            return None

    def _competition_preferred_member(self, project_id: str) -> str | None:
        """Use a persisted competition seat when bootstrapping a project."""
        try:
            with self.state.db.connect() as connection:
                row = connection.execute(
                    """SELECT a.member FROM competition_assignments a
                       JOIN competition_challenges c ON c.id=a.challenge_id
                       JOIN competition_runs r ON r.id=a.run_id
                       WHERE c.project_id=%s AND a.role<>'wp'
                         AND a.released_at IS NULL
                         AND r.status IN ('running','paused','draining')
                       ORDER BY a.position,a.id LIMIT 1""",
                    (project_id,),
                ).fetchone()
            return row["member"] if row else None
        except Exception:
            _recovery_logger.debug('Error handled in _competition_preferred_member', exc_info=True)
            return None

    def _competition_assignment(self, project_id: str, member_name: str) -> dict | None:
        """Load the active durable assignment for a Member/project pair."""
        try:
            with self.state.db.connect() as connection:
                return connection.execute(
                    """SELECT a.*,c.instance_generation FROM competition_assignments a
                       JOIN competition_challenges c ON c.id=a.challenge_id
                       JOIN competition_runs r ON r.id=a.run_id
                       WHERE c.project_id=%s AND a.member=%s AND a.role<>'wp'
                         AND a.released_at IS NULL AND r.status='running'
                       ORDER BY a.position,a.id LIMIT 1""",
                    (project_id, member_name),
                ).fetchone()
        except Exception:
            _recovery_logger.debug('Error handled in _competition_assignment', exc_info=True)
            return None

    def _global_active_members_locked(self) -> set[str]:
        return {
            name for project_members in self._members.values()
            for name in project_members
        }

    def active_member_owners(self) -> dict[str, str]:
        """Return a stable Member -> project snapshot for competition sync."""
        with self._lock:
            return {
                name: project_id
                for project_id, project_members in self._members.items()
                for name in project_members
            }

    def _throttled_log(
        self, event: str, project_id: str, key: str, **fields: Any
    ) -> None:
        """Emit ``event`` for ``(project, key)`` with exponential-backoff folding.

        A steady-state rejection logged on every tick drowns the log. This emits
        the first occurrence, then backs off 1, 2, 4 ... seconds (capped at 300)
        and folds suppressed hits into an ``attempts`` count on the next line
        that fires. The suppressed window is time-based, so a burst collapses to
        a logarithmic number of lines regardless of tick rate.
        """
        throttle_key = (event, key)
        count = self._throttle_counts.get(throttle_key, 0) + 1
        self._throttle_counts[throttle_key] = count
        now = monotonic()
        due = self._throttle_next_log.get(throttle_key)
        if due is not None and now < due:
            return
        emitted = self._throttle_emitted.get(throttle_key, 0)
        delay = min(2.0 ** emitted, 300.0)
        self._throttle_next_log[throttle_key] = now + delay
        self._throttle_emitted[throttle_key] = emitted + 1
        self.state.logger.project(
            event, project_id,
            attempts=count, next_log_in_seconds=round(delay, 1),
            **fields,
        )

    def _log_legacy_block(self, project_id: str, member_name: str, intent_id: str) -> None:
        """Rate-limit the ``legacy_member_blocked_by_competition`` event.

        While a competition owns a project, every legacy dispatch attempt for a
        non-seated Member is rejected here.  That is expected steady state, but
        logging it on each attempt produced thousands of identical lines (one
        project emitted one per second).  Emit the first occurrence per
        (project, member, intent), then back off exponentially (1, 2, 4, ...
        seconds, capped at 300) and fold the suppressed attempts into an
        ``attempts`` count on the next line that does fire.
        """
        key = (project_id, member_name, intent_id or "")
        count = self._legacy_block_counts.get(key, 0) + 1
        self._legacy_block_counts[key] = count
        now = monotonic()
        due = self._legacy_block_next_log.get(key)
        if due is not None and now < due:
            return
        emitted = self._legacy_block_emitted_counts.get(key, 0)
        delay = min(2.0 ** emitted, 300.0)
        self._legacy_block_next_log[key] = now + delay
        self._legacy_block_emitted_counts[key] = emitted + 1
        self.state.logger.project(
            "legacy_member_blocked_by_competition",
            project_id,
            member=member_name,
            intent=intent_id,
            attempts=count,
            next_log_in_seconds=round(delay, 1),
        )

    def _launch_refusal_reason(self, project_id: str, member_name: str) -> str:
        """Name the fence that refused a Member launch.

        The launch returns a bare False for several unrelated causes. Reporting
        all of them as "configured member is unavailable" sent the operator to
        the wrong configuration: a seat conflict looked like missing config.
        """

        if self._competition_project(project_id):
            seats = self._competition_members(project_id)
            if seats is not None and member_name not in seats:
                return (
                    f"seat conflict: {member_name} holds no active seat on this "
                    "challenge; refusing to start an unseated Member"
                )
        if self._member_config(member_name) is None:
            return f"configured member is unavailable: {member_name}"
        with self._lock:
            if member_name in self._global_active_members_locked():
                return (
                    f"seat conflict: {member_name} is already running on another "
                    "project"
                )
            if member_name in self._reserved_members:
                return f"member start already reserved: {member_name}"
        return f"member launch was refused: {member_name}"

    def _launch_member(
        self, project_id, member_name, intent_id, category, is_initial,
        *, reserved: bool = False,
    ) -> bool:
        if self._stop.is_set():
            return False
        if member_name == SUGILITE and is_curator_project(self.state.db, project_id):
            self._log_legacy_block(project_id, member_name, intent_id)
            return False
        if self._competition_project(project_id):
            seats = self._competition_members(project_id)
            if seats is not None and member_name not in seats:
                self._log_legacy_block(project_id, member_name, intent_id)
                return False
        cfg = self._member_config(member_name)
        if cfg is None:
            return False
        with self._lock:
            occupied = self._global_active_members_locked()
            if member_name in occupied:
                return False
            if not reserved:
                if member_name in self._reserved_members:
                    return False
                self._reserved_members.add(member_name)
        try:
            assignment = self._record_member_assignment(
                project_id, member_name, intent_id
            )
        except Exception:
            if not reserved:
                with self._lock:
                    self._reserved_members.discard(member_name)
            raise
        if assignment is None:
            if not reserved:
                with self._lock:
                    self._reserved_members.discard(member_name)
            return False
        lease_owner, lease_token = assignment
        with self._lock:
            self._intent_leases[(project_id, intent_id)] = IntentLease(
                worker=member_name,
                owner=lease_owner,
                token=lease_token,
            )
        member = None
        try:
            sandbox = self.resources.sandbox_for(project_id, member_name)
            competition_assignment = (
                self._competition_assignment(project_id, member_name)
                if self._competition_project(project_id) else None
            )
            competition_store = None
            competition_service = getattr(self.state, "competition", None)
            job_store = None
            if competition_assignment is not None:
                from backend.agent.jobs import AgentJobStore
                from backend.competition.store import CompetitionStore

                competition_store = CompetitionStore(self.state.db)
                job_store = AgentJobStore(self.state.db)
            deps = MemberDeps(
                db=self.state.db,
                logger=self.state.logger,
                sandbox=sandbox,
                mcps=self.state.mcps,
                registry=self.state.registry,
                memory=self.state.memory,
                eval_interval=self.state.config.runtime.eval_interval_steps,
                max_steps=self.state.config.runtime.max_member_steps,
                max_actions_per_task=self.state.config.runtime.max_member_actions_per_task,
                continuous=self._competition_project(project_id),
                on_report=self.handle_report,
                on_fact=self._broadcast_fact,
                evidence_dir=self.state.projects_dir / project_id / "evidence",
                on_state=(
                    (lambda reason, pid=project_id: self._pentest_refresh_state(pid, reason))
                    if category == "pentest"
                    else None
                ),
                on_message=self._send_member_message,
                on_flag=self.on_flag_found,
                lease_owner=lease_owner,
                lease_token=lease_token,
                competition_store=competition_store,
                competition_assignment=competition_assignment,
                competition_native=competition_assignment is not None,
                competition_recon_endpoint=(
                    competition_service.recon_endpoint
                    if competition_service is not None else None
                ),
                competition_recon_replay=(
                    competition_store.replay_messages
                    if competition_store is not None else None
                ),
                competition_recon_advance=(
                    competition_store.advance_message_cursor
                    if competition_store is not None else None
                ),
                runtime=self.state.config.runtime,
                job_store=job_store,
                skills=self.state.skills,
            )
            script = self.scripts.get((project_id, member_name)) or self.scripts.get(member_name)
            member = create_member(cfg, deps, script=script)
            with self._lock:
                stopping = self._stop.is_set()
                if not stopping:
                    self._members.setdefault(project_id, {})[member_name] = member
                if not reserved:
                    self._reserved_members.discard(member_name)
            if stopping:
                member.stop()
                self._release_member_assignment(
                    project_id,
                    intent_id,
                    lease_owner,
                    lease_token,
                )
                return False
            future = self.executor.submit(
                self._run_member,
                project_id,
                member,
                intent_id,
                category,
                is_initial,
            )
        except Exception:
            with self._lock:
                if not reserved:
                    self._reserved_members.discard(member_name)
            if member is not None:
                member.stop()
                with self._lock:
                    if self._members.get(project_id, {}).get(member_name) is member:
                        self._members[project_id].pop(member_name, None)
            self._release_member_assignment(
                project_id,
                intent_id,
                lease_owner,
                lease_token,
            )
            raise
        with self._lock:
            self._futures.setdefault(project_id, []).append(future)
            self._task_index[(project_id, intent_id)] = future
        return True

    def _record_member_assignment(
        self, project_id: str, member_name: str, intent_id: str
    ) -> tuple[str, str] | None:
        lease_owner = (
            f"{self.state.instance_id}:{member_name}:{intent_id}:{uuid.uuid4().hex[:10]}"
        )
        with self.state.db.connect() as conn:
            lease_token = edge_store.claim_intent(
                conn,
                project_id,
                intent_id,
                member_name,
                lease_owner=lease_owner,
                timeout=self.state.config.runtime.intent_timeout,
            )
            if lease_token is None:
                return None
            rows = conn.execute(
                "SELECT fact_id FROM intent_sources WHERE intent_id = %s AND project_id = %s ORDER BY fact_id",
                (intent_id, project_id),
            ).fetchall()
            start_fact_id = "origin"
            for row in rows:
                if node_store.fact_exists(conn, project_id, row["fact_id"]):
                    start_fact_id = row["fact_id"]
                    break
            graph_store.add_agent(
                conn,
                project_id,
                member_name,
                "member",
                state="active",
                start_fact_id=start_fact_id,
            )
            conn.execute(
                "UPDATE agents SET state = 'active', start_fact_id = %s "
                "WHERE project_id = %s AND name = %s",
                (start_fact_id, project_id, member_name),
            )
            if not graph_store.link_exists(conn, project_id, "diamond", member_name, "assign"):
                graph_store.add_link(conn, project_id, "diamond", member_name, "assign")
            if not graph_store.link_exists(conn, project_id, member_name, f"intent:{intent_id}", "explore"):
                graph_store.add_link(conn, project_id, member_name, f"intent:{intent_id}", "explore")
        return lease_owner, lease_token

    def _release_member_assignment(
        self,
        project_id: str,
        intent_id: str,
        lease_owner: str,
        lease_token: str,
    ) -> None:
        with self._lock:
            current = self._intent_leases.get((project_id, intent_id))
            if current is not None and current.token == lease_token:
                self._intent_leases.pop((project_id, intent_id), None)
        with self.state.db.connect() as connection:
            edge_store.release_intent(
                connection,
                project_id,
                intent_id,
                lease_owner=lease_owner,
                lease_token=lease_token,
            )

    def _run_member(self, project_id, member, intent_id, category, is_initial):
        try:
            seat = getattr(member.deps, "competition_assignment", None)
            if seat is not None:
                member.deps.competition_store.append_run_event(
                    seat["run_id"], "member.started",
                    {"assignment_id": seat["id"], "challenge_id": seat["challenge_id"],
                     "session_id": seat["session_id"], "member": member.name,
                     "intent_id": intent_id, "epoch": seat["epoch"]},
                )
            return asyncio.run(
                member.solve_async(project_id, intent_id, category, is_initial=is_initial)
            )
        except Exception as exc:
            _recovery_logger.debug('Error handled in _run_member', exc_info=True)
            self.state.logger.project("member_crash", project_id, member=member.name, error=str(exc))
        finally:
            with suppress(Exception):
                member.stop()
            with self._lock:
                self._members.get(project_id, {}).pop(member.name, None)
            with self.state.db.connect() as conn:
                row = graph_store.get_project_row(conn, project_id)
                if row is not None and row["status"] == "running":
                    graph_store.set_agent_state(conn, project_id, member.name, "idle")

    def stop_member(self, member_name: str) -> bool:
        """Cancel one Member's in-flight work without touching its project.

        The watchdog's middle escalation (P5c): the Member's durable session,
        its seat and everything it has recorded survive, and only the wedged
        turn is abandoned. ``stop_project`` would be far too blunt here - it
        tears down the whole challenge the Member was working on.
        """
        with self._lock:
            targets = [
                members[member_name]
                for members in self._members.values()
                if member_name in members
            ]
        for member in targets:
            member.stop()
        return bool(targets)

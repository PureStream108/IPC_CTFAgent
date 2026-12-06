from __future__ import annotations

import json

from backend.agent.jobs import INLINE_LIMIT
from backend.agent.session import AgentSessionStore, SessionConflict
from backend.members.adapters import MemberAction
from backend.members.execution.support import (
    DispatchResult,
    _recovery_logger,
)


class MemberJobsMixin:
    """Durable detached jobs and their observation digests.

    Uses the facade-owned state and locks; do not instantiate separately.
    """

    def _resolve_job_session_id(self) -> str | None:
        """Resolve the durable session that owns this Member's jobs.

        Competition seats already have an assignment session. Standalone CTF
        Members use the native runner's project session; the legacy runner gets
        a dedicated project job session so background tools are available in
        both modes. Jobs are keyed by project/member in agent_jobs, so the
        session is only the durable FK, not the curator identity.
        """
        assignment = self.deps.competition_assignment
        if isinstance(assignment, dict) and assignment.get("session_id"):
            return str(assignment["session_id"])
        if self._standalone_session_id:
            return self._standalone_session_id
        if self._job_session_cache:
            return self._job_session_cache
        project_id = self._progress_project_id
        if not project_id:
            return None
        store = AgentSessionStore(self.deps.db)
        task_key = f"jobs:{project_id}:{self.name}"
        session = store.active_session_for_task(task_key)
        if session is None:
            try:
                session = store.create_session(kind="project", task_key=task_key)
            except SessionConflict:
                session = store.active_session_for_task(task_key)
        self._job_session_cache = str(session["id"]) if session else None
        return self._job_session_cache

    def _jobs(self):
        """Return the detached-job service, or None when it cannot be backed.

        A job needs a durable row to be pollable across restarts, so without a
        store the tools report themselves unavailable instead of starting work
        whose result nothing can read back.
        """
        if self._job_service is not None:
            return self._job_service
        store = getattr(self.deps, "job_store", None)
        if store is None or not hasattr(self.deps.sandbox, "exec_detached"):
            return None
        session_id = self._resolve_job_session_id()
        if not session_id:
            return None
        from backend.agent.job_service import JobService

        project_id = self._progress_project_id
        if project_id:
            try:
                from backend.core.curator import curator_scope

                if not curator_scope(self.deps.db, project_id):
                    project_id = None
            except Exception:  # noqa: BLE001
                project_id = None
        self._job_service = JobService(
            store,
            self.deps.sandbox,
            session_id,
            project_id=project_id,
            member=self.name if project_id else None,
            intent_id=self._progress_intent_id if project_id else None,
        )
        return self._job_service

    def _dispatch_job(
        self, project_id: str, intent_id: str, action: MemberAction
    ) -> DispatchResult:
        """Run one of the four detached-job actions.

        These are the escape from the 60s ``bash`` ceiling.  Everything that
        enforces safety on ``bash`` still applies: ``JobService.start`` runs the
        same ``Guard`` check, so a long job cannot be used to run
        a command the foreground path refuses.
        """
        service = self._jobs()
        kind = action.kind
        if service is None:
            text = (
                "[job tools unavailable: this session has no durable job store, "
                "so background work could not be polled. Use bash for commands "
                "that finish within 60 seconds.]"
            )
            self._observe(text)
            return DispatchResult(invalid_action=True, observation=text)

        if kind == "job_start":
            command = self._string_arg(action.args.get("command", ""))
            if not command.strip():
                text = "[invalid job_start omitted: missing non-empty `command`]"
                self._observe(text)
                return DispatchResult(invalid_action=True, observation=text)
            result = service.start(command)
        else:
            job_id = self._string_arg(action.args.get("job_id", "")).strip()
            if kind == "job_status" and not job_id:
                result = service.jobs()
            elif not job_id:
                text = f"[invalid {kind} omitted: missing `job_id`]"
                self._observe(text)
                return DispatchResult(invalid_action=True, observation=text)
            elif kind == "job_status":
                result = service.status(job_id)
            elif kind == "job_cancel":
                result = service.cancel(job_id)
            else:
                stream = self._string_arg(action.args.get("stream", "stdout")) or "stdout"
                raw_offset = action.args.get("offset")
                offset = None
                if isinstance(raw_offset, (int, float)) and not isinstance(raw_offset, bool):
                    offset = int(raw_offset)
                elif isinstance(raw_offset, str) and raw_offset.strip().isdigit():
                    offset = int(raw_offset.strip())
                raw_limit = action.args.get("limit")
                limit = int(raw_limit) if isinstance(raw_limit, (int, float)) else INLINE_LIMIT
                result = service.logs(
                    job_id, stream=stream, offset=offset, limit=limit
                )

        text = f"[{kind}] " + json.dumps(result, ensure_ascii=False, default=str)
        if not result.get("ok", True):
            failed = self._tool_result(
                ok=False,
                text=text,
                error_code="JOB_FAILED",
                hint=(
                    "a job reported as lost has an unknown result, never a "
                    "successful one; re-run the work or verify it another way"
                ),
            )
            text += self._tool_result_suffix(failed)
        self._observe(text)
        self._renew_session_writer()
        self.deps.logger.tool(
            kind,
            project_id,
            member=self.name,
            intent=intent_id,
            job_id=result.get("job_id"),
            state=result.get("state"),
            ok=bool(result.get("ok", True)),
        )
        if not result.get("ok", True):
            return DispatchResult(invalid_action=True, observation=text)
        return DispatchResult(observation=text)

    def _consume_job_digests(self, project_id: str) -> list[str]:
        """Read porcelain summaries of this Member's completed background jobs.

        Sugilite writes these rows; the original executor reads them at the
        start of its next turn. Raw output stays in the job logs/artifacts, so
        a digest is an index, never a replacement for evidence.
        """
        store = getattr(self.deps, "job_store", None)
        if store is None:
            return []
        try:
            rows = store.curated_digests(project_id, self.name, limit=3)
        except Exception:
            _recovery_logger.debug("job digest lookup failed", exc_info=True)
            return []
        if not rows:
            return []
        from backend.agent.job_digest import format_job_digest

        rendered: list[str] = []
        for row in rows:
            try:
                rendered.append(format_job_digest(row, max_chars=2200))
            except Exception:
                _recovery_logger.debug("job digest format failed", exc_info=True)
        if rendered:
            try:
                store.mark_digests_delivered([row["id"] for row in rows])
            except Exception:
                _recovery_logger.debug("job digest delivery mark failed", exc_info=True)
        return rendered

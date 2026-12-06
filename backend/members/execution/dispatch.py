from __future__ import annotations

import asyncio
import json
import re
from typing import Any

from backend.blackboard import graph_store, node_store
from backend.core.ipc import FlagAlreadyRejected
from backend.mcp.mcp_client import MCPRegistrySession
from backend.members.adapters import MemberAction
from backend.members.execution.support import (
    MCP_OUTPUT_BUDGET,
    MEMORY_GET_BUDGET,
    DispatchResult,
    SolveResult,
    _IntentLeaseLost,
    _recovery_logger,
)
from backend.memory.memory_search import preview as mem_preview, search as mem_search
from backend.sandbox.guard import command_guard
from backend.sandbox.output import clip


class MemberDispatchMixin:
    """Tool-result contract and dispatch of model actions to domain operations.

    Uses the facade-owned state and locks; do not instantiate separately.
    """

    @staticmethod
    def _tool_result(
        *, ok: bool, text: str, exit_code: int | None = None,
        timed_out: bool = False, truncated: bool = False,
        artifact: str | None = None, error_code: str = "", hint: str = "",
    ) -> dict[str, Any]:
        return {
            "ok": ok,
            "exit_code": exit_code,
            "timed_out": timed_out,
            "truncated": truncated,
            "artifact": artifact,
            "error_code": error_code,
            "hint": hint,
            "text": text,
        }

    @classmethod
    def _tool_result_suffix(cls, result: dict[str, Any]) -> str:
        payload: dict[str, Any] = {"ok": bool(result.get("ok"))}
        for key in cls.TOOL_RESULT_KEYS[1:]:
            value = result.get(key)
            if value not in (None, "", False):
                payload[key] = value
        return "\n[tool_result] " + json.dumps(payload, ensure_ascii=False)

    @classmethod
    def _needs_tool_result(cls, result: dict[str, Any]) -> bool:
        return bool(
            not result.get("ok") or result.get("truncated") or result.get("timed_out")
        )

    @staticmethod
    def _first_artifact_path(artifacts: Any) -> str | None:
        if not isinstance(artifacts, dict):
            return None
        for stream in ("stdout", "stderr"):
            entry = artifacts.get(stream)
            if isinstance(entry, dict) and entry.get("path"):
                return str(entry["path"])
        return None

    async def _dispatch(self, project_id, intent_id, category, action, step, mcp_session, *, allow_intent):
        """Enforce tightened bindings before any command reaches the executor."""
        from backend.competition.plans import repeated_bindings

        self._plan_steps = max(getattr(self, "_plan_steps", 0), step)
        d = self.deps
        assignment = getattr(d, "competition_assignment", None)
        if assignment is not None:
            if action.kind in {"memory", "memory_get"} or (
                action.kind == "tool" and str(action.args.get("server", "")).lower() == "memory"
                and action.args.get("tool") != "memory_catalog"
            ):
                return DispatchResult(invalid_action=True, observation="Cross-run memory is available to the scheduler only.")
            if callable(getattr(d.competition_store, "active_plans", None)):
                plans = await asyncio.to_thread(d.competition_store.active_plans, assignment["challenge_id"])
                for plan in plans:
                    repeats = repeated_bindings(action.kind, action.args, plan.get("ban_repeats") or [])
                    self._plan_repeats.update(repeats)
                    if repeats and plan.get("misses", 0) > 0:
                        return DispatchResult(invalid_action=True, observation="【约束】禁止重复：" + "；".join(repeats))
        dispatched = await self._dispatch_action(project_id, intent_id, category, action, step, mcp_session, allow_intent=allow_intent)
        if dispatched.graph_action in {"fact", "conclude", "flag", "pentest"}:
            self._plan_graph_actions = True
        return dispatched

    async def _dispatch_action(        self,
        project_id,
        intent_id,
        category,
        action: MemberAction,
        step,
        mcp_session: MCPRegistrySession,
        *,
        allow_intent: bool,
    ) -> DispatchResult:
        d = self.deps
        kind = action.kind
        if kind == "skill_read":
            return await asyncio.to_thread(
                self._dispatch_skill_read, project_id, intent_id, category, action
            )
        if kind == "pentest_repair_tool":
            return await asyncio.to_thread(
                self._dispatch_repair, project_id, intent_id, category, action, step
            )
        if kind.startswith("pentest_"):
            from backend.pentest import store as pentest_store
            if category != "pentest":
                return DispatchResult(invalid_action=True, observation="pentest tools require a pentest project")
            try:
                prepared_evidence = None
                if kind == "pentest_record_evidence" and d.evidence_dir is not None:
                    from backend.pentest.evidence import archive_pages
                    prepared_evidence = await asyncio.to_thread(archive_pages, d.sandbox.read_page,
                                                               action.args.get("path", ""), d.evidence_dir)
                with d.db.connect() as conn:
                    if kind == "pentest_board":
                        board = pentest_store.snapshot(conn, project_id)
                        result = {**board, "records": board["records"][-100:], "events": board["events"][-20:]}
                    else:
                        assignment = d.competition_assignment or {}
                        actor = {"member": self.name, "intent_id": intent_id, "lease_owner": d.lease_owner,
                                 "lease_token": d.lease_token, "assignment": assignment,
                                 "session_id": assignment.get("session_id"), "epoch": assignment.get("epoch"),
                                 "instance_generation": assignment.get("instance_generation")}
                        result = pentest_store.apply(conn, project_id, kind.removeprefix("pentest_"), {k: v for k, v in action.args.items() if k != "thought"},
                                                     actor=actor, read_artifact=(lambda _: prepared_evidence) if prepared_evidence is not None else d.sandbox.read_file)
                    status = graph_store.get_project_row(conn, project_id)["status"]
                text = json.dumps(result, ensure_ascii=False, default=str)
                d.logger.project("pentest.action", project_id, member=self.name, operation=kind, record_id=result.get("id"))
                if status == "completed":
                    return DispatchResult(result=SolveResult(status="completed", steps=step), graph_action="pentest", observation=text)
                return DispatchResult(graph_action="pentest", observation=text)
            except (ValueError, KeyError, OSError) as exc:
                return DispatchResult(invalid_action=True, observation=str(exc))
        if kind == "bash":
            cmd = self._string_arg(action.args.get("command", ""))
            if not cmd.strip():
                d.logger.project(
                    "invalid_bash_action",
                    project_id,
                    member=self.name,
                    intent=intent_id,
                    keys=sorted(action.args),
                )
                text = "[invalid bash action omitted: missing non-empty `command`]"
                self._observe(text)
                return DispatchResult(invalid_action=True, observation=text)
            decision = command_guard.check(cmd, kind=kind, category=category)
            if decision.blocked:
                event = (
                    "host_path_command_blocked"
                    if decision.rule == "host_path"
                    else "command_guard_blocked"
                )
                d.logger.project(
                    event,
                    project_id,
                    member=self.name,
                    intent=intent_id,
                    command=cmd[:2000],
                    reason=decision.reason,
                    rule=decision.rule,
                    category=decision.category,
                )
                text = f"[command blocked: {decision.reason}]"
                blocked = self._tool_result(
                    ok=False,
                    text=text,
                    error_code="DENIED_POLICY",
                    hint=(
                        "no command was executed; rewrite it so every path stays "
                        "inside the container"
                    ),
                )
                text += self._tool_result_suffix(blocked)
                self._observe(text)
                knowledge = (
                    ["host_path_command_blocked"]
                    if decision.rule == "host_path"
                    else [f"command_blocked:{decision.rule}"]
                )
                return DispatchResult(
                    invalid_action=True,
                    invalid_knowledge=knowledge,
                    observation=text,
                )
            if decision.warned:
                d.logger.project(
                    "member_command_warned",
                    project_id,
                    member=self.name,
                    intent=intent_id,
                    command=cmd[:2000],
                    reason=decision.reason,
                    rule=decision.rule,
                    category=decision.category,
                )
            res = await asyncio.to_thread(d.sandbox.exec, cmd, timeout=60)
            from backend.sandbox.output import preview_text

            missing_command = self._missing_command_from_result(cmd, res.stderr)
            budget = getattr(d.runtime, "tool_output_bytes", 16384)
            text = preview_text(f"$ {preview_text(cmd, 2048)}\n{res.stdout}\n{res.stderr}".strip(), budget)
            artifacts = getattr(res, "artifacts", {})
            artifact_path = self._first_artifact_path(artifacts)
            error_code = ""
            hint = ""
            if res.timed_out:
                error_code = "TIMEOUT"
                hint = "use job_start for work that needs more than 60 seconds"
            elif missing_command:
                error_code = "NOT_FOUND"
                hint = (
                    f"{missing_command} is not installed; use the install action "
                    "or pick an installed fallback from tools.txt"
                )
            elif res.exit_code not in (0, None):
                error_code = "COMMAND_FAILED"
            if artifact_path:
                hint = (hint + "; " if hint else "") + f"artifact_read {artifact_path}"
            result = self._tool_result(
                ok=res.ok, text=text, exit_code=res.exit_code,
                timed_out=res.timed_out, truncated=bool(artifact_path),
                artifact=artifact_path, error_code=error_code, hint=hint,
            )
            process = {"exit_code": res.exit_code, "timed_out": res.timed_out,
                       "duration_seconds": getattr(res, "duration_seconds", None),
                       "output_truncated": bool(artifacts), "artifacts": artifacts,
                       "error_code": error_code, "artifact": artifact_path,
                       "ok": res.ok}
            if artifacts:
                text += "\n[output artifacts] " + json.dumps(artifacts, ensure_ascii=False)
            if res.timed_out:
                text += "\nCommand timed out. Use job_start for work that requires more than 60 seconds."
            if self._needs_tool_result(result):
                text += self._tool_result_suffix(result)
            result["text"] = text
            self._observe(text)
            self._observe_webui_links(project_id, cmd, res.stdout, res.stderr)
            d.logger.tool(
                "bash",
                project_id,
                member=self.name,
                command=cmd,
                exit_code=res.exit_code,
                stdout=res.stdout[:4000],
                stderr=res.stderr[:4000],
                process=process,
            )
            if missing_command:
                knowledge = await asyncio.to_thread(
                    self._record_unavailable_cli, project_id, intent_id, missing_command
                )
                return DispatchResult(
                    invalid_action=True, invalid_knowledge=knowledge, observation=text
                )
            return DispatchResult(observation=text, process=process)
        if kind == "job_wait":
            service = self._jobs()
            if service is None:
                return DispatchResult(invalid_action=True, observation="job service unavailable")
            job_id = self._string_arg(action.args.get("job_id", ""))
            timeout = max(1, min(15, int(action.args.get("timeout", 5))))
            result = await asyncio.to_thread(service.wait, job_id, timeout=timeout, cancel=self._stop)
            return DispatchResult(observation="[job_wait] " + json.dumps(result, ensure_ascii=False, default=str))
        if kind == "artifact_read":
            reader = getattr(d.sandbox, "read_page", None)
            if not callable(reader):
                return DispatchResult(invalid_action=True, observation="artifact paging unavailable")
            path = self._string_arg(action.args.get("path", ""))
            try:
                result = await asyncio.to_thread(
                    reader, path,
                    offset=max(0, int(action.args.get("offset", 0))),
                    limit=max(1, min(8192, int(action.args.get("limit", 8192)))),
                )
            except Exception as exc:
                # A rejected page is an ordinary tool error, not the end of the
                # turn: the Member still has the transcript, the workspace and
                # the job log to recover from. Letting the exception escape the
                # dispatcher used to kill the whole native round on a mistyped
                # or already-collected artifact path.
                return DispatchResult(
                    invalid_action=True,
                    observation=json.dumps({
                        "ok": False,
                        "path": path,
                        "error": f"{type(exc).__name__}: {exc}",
                        "hint": (
                            "artifact_read only serves files under this workspace "
                            "(/workspace/..., or a path printed by bash). Re-run the command "
                            "with its output redirected into the workspace, or use job_logs for "
                            "a background job."
                        ),
                    }, ensure_ascii=False),
                )
            return DispatchResult(observation=json.dumps(result, ensure_ascii=False))
        if kind in ("job_start", "job_status", "job_logs", "job_cancel"):
            return await asyncio.to_thread(
                self._dispatch_job, project_id, intent_id, action
            )
        if kind == "install":
            return await asyncio.to_thread(
                self._install_packages, project_id, intent_id, action
            )
        if kind in ("list_tools", "get_tool"):
            return self._dispatch_tool_lookup(project_id, category, action)
        if kind == "tool":
            server = self._string_arg(action.args.get("server", ""))
            tool = self._string_arg(action.args.get("tool", ""))
            args = action.args.get("args", {})
            if not isinstance(args, dict):
                args = {}
            if not str(server).strip() or not str(tool).strip():
                d.logger.project(
                    "invalid_tool_action",
                    project_id,
                    member=self.name,
                    intent=intent_id,
                    keys=sorted(action.args),
                )
                text = "[invalid tool action omitted: missing `server` or `tool`]"
                self._observe(text)
                return DispatchResult(invalid_action=True, observation=text)
            failure: str | None = None
            try:
                out = await mcp_session.call_tool(server, tool, args)
            except Exception as exc:
                _recovery_logger.debug('Error handled in _dispatch', exc_info=True)
                failure = f"{type(exc).__name__}: {exc}"
                out = {"error": failure}
            text = clip(
                f"[mcp:{server}.{tool}] {out}",
                MCP_OUTPUT_BUDGET,
                hint="call artifact_read or job_logs for the rest",
            )
            if failure is None and isinstance(out, dict) and out.get("error"):
                failure = str(out["error"])[:400]
            if failure is not None:
                result = self._tool_result(
                    ok=False,
                    text=text,
                    error_code="MCP_UNAVAILABLE",
                    hint=(
                        "the MCP server did not answer; use the native list_tools/"
                        "get_tool, or retry once the server is registered"
                    ),
                )
                text += self._tool_result_suffix(result)
            self._observe(text)
            artifact = out if isinstance(out, dict) and out.get("artifact_id") else {}
            d.logger.tool(
                "mcp_call",
                project_id,
                member=self.name,
                server=server,
                tool=tool,
                artifact_id=artifact.get("artifact_id"),
                relative_path=artifact.get("relative_path"),
                artifact_size=artifact.get("size"),
                artifact_sha256=artifact.get("sha256"),
            )
            return DispatchResult(observation=text)
        if kind == "memory":
            query = self._string_arg(action.args.get("query", ""))
            category = self._string_arg(action.args.get("category", "")) or None
            try:
                limit = int(action.args.get("limit") or 5)
            except (TypeError, ValueError):
                limit = 5
            limit = max(1, min(limit, 10))
            hits = mem_search(d.memory, query, category=category, limit=limit)
            if hits:
                rows = [
                    f"{memory.id} [{memory.category}] {memory.title} :: {mem_preview(memory.content)}"
                    for memory, _score in hits
                ]
                text = f"[memory:{query}] {len(rows)} hit(s); call memory_get with an id for the full method\n" + "\n".join(rows)
            else:
                text = (
                    f"[memory:{query}] no stored method matched; "
                    "retry with an English technique keyword, a product name or a CVE id"
                )
            self._observe(text)
            d.logger.memory("search", project_id, member=self.name, query=query, hits=len(hits))
            return DispatchResult(observation=text)
        if kind == "memory_get":
            memory_id = self._string_arg(action.args.get("id", ""))
            memory = d.memory.get(memory_id) if memory_id else None
            if memory is None:
                text = f"[memory_get:{memory_id}] no memory with that id"
            else:
                body = memory.content
                if len(body) > MEMORY_GET_BUDGET:
                    body = body[:MEMORY_GET_BUDGET] + f"\n…(truncated at {MEMORY_GET_BUDGET} chars)"
                text = (
                    f"[memory_get:{memory.id}] {memory.title}\n"
                    f"category: {memory.category} | tags: {', '.join(memory.tags)}\n{body}"
                )
            self._observe(text)
            d.logger.memory("get", project_id, member=self.name, id=memory_id, found=memory is not None)
            return DispatchResult(observation=text)
        if kind == "tool_search":
            query = self._string_arg(action.args.get("query", ""))
            tools = d.registry.search(
                query, available_mcps=self._available_mcp_names()
            )
            text = f"[tool_search:{query}] " + ", ".join(t.name for t in tools)
            self._observe(text)
            d.logger.tool("tool_search", project_id, member=self.name, query=query)
            return DispatchResult(observation=text)
        if kind == "report":
            report = self._submit_report(project_id, intent_id, action)
            return DispatchResult(graph_action="report" if report is not None else None)
        if kind == "fact":
            description = self._string_arg(action.args.get("description", "")).strip()
            evidence = self._string_arg(action.args.get("evidence", "")).strip()
            artifacts = action.args.get("artifacts", [])
            if not description or not evidence or len(description) > 1800 or len(evidence) > 1800:
                return DispatchResult(invalid_action=True, observation="publish_fact requires a bounded claim and concrete evidence")
            if not isinstance(artifacts, list) or len(artifacts) > 8 or len(json.dumps(artifacts)) > 4096:
                return DispatchResult(invalid_action=True, observation="invalid artifact handoff")
            for artifact in artifacts:
                if (not isinstance(artifact, dict) or not str(artifact.get("path", "")).startswith("/workspace/shared/")
                        or not re.fullmatch(r"[a-fA-F0-9]{64}", str(artifact.get("sha256", "")))):
                    return DispatchResult(invalid_action=True, observation="shared artifacts need a /workspace/shared/ path and SHA-256")
            text = description + "\nEvidence: " + evidence
            if artifacts:
                text += "\nArtifacts: " + json.dumps(artifacts, ensure_ascii=False)
            with d.db.connect() as connection:
                connection.execute("SELECT id FROM projects WHERE id=%s FOR UPDATE", (project_id,))
                owned = connection.execute(
                    """SELECT id FROM intents WHERE project_id=%s AND id=%s AND worker=%s AND lease_owner=%s
                       AND lease_token=%s AND lease_expires_at>now() AND to_fact_id IS NULL FOR UPDATE""",
                    (project_id, intent_id, self.name, d.lease_owner, d.lease_token),
                ).fetchone()
                if owned is None:
                    raise _IntentLeaseLost("intent lease lost before fact publication")
                old = connection.execute("SELECT id FROM facts WHERE project_id=%s AND description=%s LIMIT 1", (project_id, text)).fetchone()
                if old:
                    fact_id = old["id"]
                else:
                    fact = node_store.reserve_fact(connection, project_id, text)
                    node_store.insert_fact(connection, project_id, fact.id, fact.description)
                    fact_id = fact.id
                    graph_store.add_link(connection, project_id, self.name, f"fact:{fact_id}", "explore")
            if not old:
                # Same-session re-injection (plan VI 2.2): the publisher never
                # receives its own broadcast, so queue it here before the
                # orchestrator fans the fact out to the other members.
                self.note_facts([{"id": fact_id, "description": text}])
                if d.on_fact:
                    d.on_fact(project_id, fact_id, self.name)
            d.logger.project("member_fact_published", project_id, member=self.name, fact_id=fact_id, artifacts=artifacts)
            return DispatchResult(graph_action="fact", observation=f"Published fact {fact_id}; your intent remains active.")
        if kind == "message":
            receiver = self._string_arg(action.args.get("receiver", "")).strip()
            content = self._string_arg(action.args.get("content", "")).strip()
            if not receiver or receiver == self.name or not content or len(content) > 1800 or d.on_message is None:
                return DispatchResult(invalid_action=True, observation="message needs one active teammate and bounded content")
            result = d.on_message(project_id, self.name, receiver,
                                  {"kind": "member_message", "content": content, "reply_to": action.args.get("reply_to", ""),
                                   "_request_id": f"{intent_id}:{d.lease_token}:{step}",
                                   "_sender_session_id": (getattr(d, "competition_assignment", None) or {}).get("session_id") or getattr(self, "_standalone_session_id", None)})
            return DispatchResult(graph_action="message", observation=json.dumps(result, ensure_ascii=False))
        if kind == "intent":
            if not allow_intent:
                d.logger.project(
                    "intent_budget_exhausted",
                    project_id,
                    member=self.name,
                    intent=intent_id,
                    description=action.args.get("description", "explore"),
                )
                return DispatchResult()
            created = self._declare_intent(project_id, intent_id, action)
            return DispatchResult(graph_action="intent" if created is not None else None)
        if kind == "conclude":
            return DispatchResult(result=self._conclude(project_id, intent_id, action), graph_action="conclude")
        if kind == "flag":
            try:
                return DispatchResult(
                    result=self._raise_flag(project_id, intent_id, action, step),
                    graph_action="flag",
                )
            except FlagAlreadyRejected as exc:
                # A duplicate of a platform-rejected string is an ordinary tool
                # error: the intent stays open and the worker must derive a
                # different flag instead of resubmitting this one.
                return DispatchResult(
                    invalid_action=True,
                    observation=json.dumps({
                        "ok": False,
                        "error": str(exc),
                        "hint": (
                            "The platform already rejected this exact flag for this challenge. "
                            "Re-derive it from the challenge material; do not resubmit the same string."
                        ),
                    }, ensure_ascii=False),
                )
        if kind == "done":
            reason = self._string_arg(action.args.get("reason", "member gave up")) or "member gave up"
            concluded = self._conclude_with_description(
                project_id, intent_id, f"member stopped: {reason}"[:500]
            )
            self._release(project_id, intent_id)
            d.logger.project("member_done", project_id, member=self.name, reason=reason)
            return DispatchResult(
                result=SolveResult(status="done", steps=step),
                graph_action="conclude" if concluded.status == "concluded" else None,
            )
        return DispatchResult()

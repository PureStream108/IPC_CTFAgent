from __future__ import annotations

import asyncio
import hashlib
import json

from backend.competition.conversation import ToolCall
from backend.core.ipc import FlagConflictError
from backend.mcp.mcp_client import MCPRegistrySession
from backend.members.adapters import DecisionOutputError, ProviderError
from backend.members.execution.support import (
    SolveResult,
    _recovery_logger,
)


class LegacyExecutionMixin:
    """Compatibility execution loop for adapters without a streaming turn surface.

    Uses the facade-owned state and locks; do not instantiate separately.
    """

    async def _solve_with_mcp(
        self,
        project_id: str,
        intent_id: str,
        category: str,
        is_initial: bool,
        mcp_session: MCPRegistrySession,
    ) -> SolveResult:
        d = self.deps
        self._restore_progress(project_id, intent_id)
        d.logger.project(
            "member_start",
            project_id,
            member=self.name,
            intent=intent_id,
            initial=is_initial,
            restored_observations=len(self.observations),
        )
        streaming, stream_reason = self._streaming_enabled()
        if streaming:
            return await self._solve_with_native_session(
                project_id,
                intent_id,
                category,
                is_initial,
                mcp_session,
            )
        d.logger.project(
            "member_driver",
            project_id,
            member=self.name,
            intent=intent_id,
            driver="legacy_fallback",
            reason=stream_reason,
            level="warning" if stream_reason == "adapter_without_turn_surface" else "info",
        )
        if not self._claim(project_id, intent_id):
            return SolveResult(status="stalled", steps=0, error="intent lease unavailable")
        session_runner = self._competition_session()
        if getattr(d, "competition_assignment", None) is None:
            from backend.agent.runtime import AgentRuntime
            session_runner = AgentRuntime(
                self._make_standalone_writer(project_id, intent_id), None, None,
                system=f"Persistent project session for Member {self.name}", tools=[],
            )
            self._session_runner = session_runner
        if session_runner is not None:
            try:
                existing = session_runner.writer.events(0, 1)
                if not existing:
                    session_runner.record_user_message(
                        f"Begin the persistent {category} challenge session for intent {intent_id}."
                    )
            except Exception as exc:
                _recovery_logger.debug('Error handled in _solve_with_mcp', exc_info=True)
                self._session_recording_failed = True
                d.logger.project(
                    "competition_session_restore_failed",
                    project_id,
                    member=self.name,
                    error=f"{type(exc).__name__}: {exc}",
                )
                return SolveResult(
                    status="stalled", steps=0,
                    error="competition session could not be restored",
                )
        await asyncio.to_thread(self._seed_tool_inventory, project_id)
        await asyncio.to_thread(self._prime_tool_context, project_id, intent_id, category)
        step = 0
        task_budget = max(1, min(d.max_steps, d.max_actions_per_task))
        graph_actions: list[str] = []
        branch_intents = 0
        invalid_actions = 0
        while (d.continuous or step < task_budget) and not self._stop.is_set():
            step += 1
            if session_runner is not None:
                shared = self._drain_before_turn(session_runner, project_id)
                for message in shared:
                    self._observe(message["content"])
            evaluate_now = step % d.eval_interval == 0
            context = self._build_context(project_id, intent_id, category, step, is_initial, evaluate_now)
            if session_runner is not None:
                # decide() adapters are stateless: reconstruct their bounded shared
                # context from the same transcript that fences mailbox ACKs.
                with d.db.connect() as conn:
                    rows = conn.execute("SELECT payload FROM agent_events WHERE session_id=%s AND event_key LIKE 'recon:%%' ORDER BY sequence DESC LIMIT 8",
                                        (session_runner.session_id,)).fetchall()
                recent, chars = [], 0
                budget = getattr(d.runtime, "collaboration_context_budget_chars", 4000)
                for row in rows:
                    for message in row["payload"].get("messages", []):
                        size = len(message.get("content", ""))
                        if chars + size <= budget:
                            recent.append(message)
                            chars += size
                context["shared_messages"] = list(reversed(recent))
            try:
                action = self.adapter.decide(context)
            except DecisionOutputError as exc:
                d.logger.llm(
                    "decision_parse_error",
                    project_id,
                    member=self.name,
                    intent=intent_id,
                    step=step,
                    attempts=exc.attempts,
                )
                d.logger.project(
                    "member_error",
                    project_id,
                    member=self.name,
                    intent=intent_id,
                    error=str(exc),
                    retryable=True,
                )
                self._release(project_id, intent_id)
                return SolveResult(
                    status="failed",
                    steps=step,
                    error=str(exc),
                    retryable=True,
                    error_kind="model_output",
                )
            except ProviderError as exc:
                error = f"{type(exc).__name__}: {exc}"
                d.logger.project(
                    "member_error",
                    project_id,
                    member=self.name,
                    intent=intent_id,
                    error=error,
                    retryable=exc.retryable,
                    provider=exc.provider,
                    status_code=exc.status_code,
                )
                self._release(project_id, intent_id)
                return SolveResult(
                    status="failed",
                    steps=step,
                    error=error,
                    retryable=exc.retryable,
                    error_kind="provider",
                )
            except Exception as exc:
                _recovery_logger.debug('Error handled in _solve_with_mcp', exc_info=True)
                error = f"{type(exc).__name__}: {exc}"
                d.logger.project(
                    "member_error",
                    project_id,
                    member=self.name,
                    intent=intent_id,
                    error=error,
                    retryable=True,
                )
                self._release(project_id, intent_id)
                return SolveResult(
                    status="failed",
                    steps=step,
                    error=error,
                    retryable=True,
                    error_kind="member_runtime",
                )
            if self._stop.is_set():
                self._release(project_id, intent_id)
                d.logger.project(
                    "member_stopped",
                    project_id,
                    member=self.name,
                    intent=intent_id,
                    steps=step,
                )
                return SolveResult(status="stopped", steps=step)
            d.logger.llm("decide", project_id, member=self.name, step=step,
                         thought=action.thought, action=action.kind)
            if not self._heartbeat(project_id, intent_id):
                self._release(project_id, intent_id)
                d.logger.project(
                    "intent_lease_lost",
                    project_id,
                    member=self.name,
                    intent=intent_id,
                    steps=step,
                )
                return SolveResult(status="stalled", steps=step, error="intent lease lost")
            loop_status = self._record_action_signature(action)
            if loop_status == "warn":
                self._observe(
                    "[stuckness] You have repeated the same action signature several times. "
                    "Stop replaying it and switch to a distinct exploit class, tool, or evidence source."
                )
                d.logger.project(
                    "member_loop_warning",
                    project_id,
                    member=self.name,
                    intent=intent_id,
                    steps=step,
                )
            if loop_status == "break":
                self._submit_stall_report(
                    project_id,
                    intent_id,
                    category,
                    step,
                    difficulty_hint="medium",
                    extra_knowledge=["action_signature_repeat"],
                )
                self._release(project_id, intent_id)
                d.logger.project("member_loop_detected", project_id, member=self.name, intent=intent_id, steps=step)
                return SolveResult(status="stalled", steps=step)

            session_call: ToolCall | None = None
            if session_runner is not None:
                signature = hashlib.sha256(
                    json.dumps(
                        {"kind": action.kind, "args": action.args},
                        sort_keys=True, ensure_ascii=False, separators=(",", ":"),
                    ).encode()
                ).hexdigest()[:24]
                call_id = f"legacy:{intent_id}:{step}:{signature}"
                old_call_id = f"legacy:{intent_id}:{signature}"
                if session_runner.call_state(call_id) is None and session_runner.call_state(old_call_id) is not None:
                    call_id = old_call_id  # Preserve the effect fence for pre-upgrade transcripts.
                session_call = ToolCall(call_id, action.kind, action.args)
                prior = session_runner.call_state(call_id)
                if prior == "done":
                    self._observe("[replayed competition action result restored from durable session]")
                    continue
                if prior == "pending":
                    unknown = {"status": "unknown", "reason": "worker restarted during tool execution"}
                    session_runner.record_tool_result(
                        session_call,
                        {"role": "tool", "tool_call_id": call_id, "content": json.dumps(unknown)},
                    )
                    self._observe("[previous competition tool call is unknown; do not replay it]")
                    continue
                if not self._record_competition_event(
                    lambda runner, action=action, call_id=call_id: runner.record_provider_message(
                        {"role": "assistant", "content": json.dumps(
                            {"action": action.kind, "arguments": action.args},
                            ensure_ascii=False,
                        )},
                        event_key=f"provider:{call_id}",
                        text=action.thought,
                    )
                ):
                    self._release(project_id, intent_id)
                    return SolveResult(status="stalled", steps=step, error="session lease lost")
                if not self._record_competition_event(
                    lambda runner, session_call=session_call: runner.record_tool_call(session_call)
                ):
                    self._release(project_id, intent_id)
                    return SolveResult(status="stalled", steps=step, error="session lease lost")

            try:
                dispatched = await self._dispatch(
                        project_id,
                        intent_id,
                        category,
                        action,
                        step,
                        mcp_session,
                        allow_intent=branch_intents < 1,
                    )
            except FlagConflictError as exc:
                self._release(project_id, intent_id)
                d.logger.project(
                    "member_flag_conflict",
                    project_id,
                    member=self.name,
                    intent=intent_id,
                    error=str(exc),
                )
                return SolveResult(
                    status="stalled",
                    steps=step,
                    error=str(exc),
                    retryable=False,
                    error_kind="flag_conflict",
                )
            except ValueError as exc:
                self._release(project_id, intent_id)
                d.logger.project(
                    "member_validation_error",
                    project_id,
                    member=self.name,
                    intent=intent_id,
                    error=str(exc),
                    retryable=False,
                    error_kind="terminal_validation",
                )
                return SolveResult(
                    status="stalled",
                    steps=step,
                    error=str(exc),
                    retryable=False,
                    error_kind="terminal_validation",
                )
            if session_runner is not None and session_call is not None:
                result_payload = {
                    "status": "ok",
                    "graph_action": dispatched.graph_action,
                    "invalid_action": dispatched.invalid_action,
                    "terminal": dispatched.result.status if dispatched.result else None,
                }
                if not self._record_competition_event(
                    lambda runner, result_payload=result_payload, session_call=session_call: runner.record_tool_result(
                        session_call,
                        {
                            "role": "tool",
                            "tool_call_id": session_call.id,
                            "content": json.dumps(result_payload, ensure_ascii=False),
                        },
                    )
                ):
                    self._release(project_id, intent_id)
                    return SolveResult(status="stalled", steps=step, error="session lease lost")
            if dispatched.graph_action is not None:
                graph_actions.append(dispatched.graph_action)
                if dispatched.graph_action == "intent":
                    branch_intents += 1
            if dispatched.invalid_action:
                invalid_actions += 1
                if invalid_actions >= 2:
                    invalid_knowledge = dispatched.invalid_knowledge or []
                    self._submit_stall_report(
                        project_id,
                        intent_id,
                        category,
                        step,
                        difficulty_hint="medium",
                        extra_knowledge=["invalid_action_contract", *invalid_knowledge],
                    )
                    self._release(project_id, intent_id)
                    d.logger.project(
                        "member_invalid_action_limit",
                        project_id,
                        member=self.name,
                        intent=intent_id,
                        steps=step,
                    )
                    return SolveResult(status="stalled", steps=step)
            else:
                invalid_actions = 0
            if dispatched.result is not None:
                self._release(project_id, intent_id)
                return dispatched.result
        if self._stop.is_set():
            self._release(project_id, intent_id)
            d.logger.project("member_stopped", project_id, member=self.name, intent=intent_id, steps=step)
            return SolveResult(status="stopped", steps=step)

        if not graph_actions:
            self._submit_stall_report(project_id, intent_id, category, step)
        self._release(project_id, intent_id)
        status = "done" if graph_actions else "stalled"
        d.logger.project(
            "member_task_finished",
            project_id,
            member=self.name,
            intent=intent_id,
            status=status,
            steps=step,
            graph_actions=graph_actions,
        )
        return SolveResult(status=status, steps=step)

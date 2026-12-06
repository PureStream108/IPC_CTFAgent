from __future__ import annotations

import asyncio
import json
import os
from typing import Any

from backend.agent.runtime import AgentRuntime
from backend.agent.session import SessionConflict, SessionNeedsRebuild
from backend.competition.conversation import ConversationAdapter
from backend.competition.runtime import SessionRunner
from backend.competition.store import CompetitionConflict
from backend.core.ipc import FlagConflictError
from backend.mcp.mcp_client import MCPRegistrySession
from backend.members.adapters import ACTION_KINDS, MemberAction, ProviderError
from backend.members.execution.support import (
    SolveResult,
    _recovery_logger,
    build_native_system_prompt,
)
from backend.members.member_tools import (
    action_payload,
    is_parallel_safe,
    is_terminal,
    tools_for_category,
)


class NativeExecutionMixin:
    """Provider-native runtime bridge, compaction and turn execution.

    Uses the facade-owned state and locks; do not instantiate separately.
    """

    @staticmethod
    def _native_action_tool() -> dict[str, Any]:
        """The legacy single tool. Deprecated; kept only as a last-resort fallback.

        Superseded by :data:`backend.members.member_tools.MEMBER_TOOLS`, which
        gives each of the 18 actions its own schema so the provider validates
        arguments and the runtime can tell a read from a side effect. This shape
        exists for a provider that rejects the multi-tool schema outright; no
        production path selects it, so treat it as deprecated and remove it once
        no adapter needs it.
        """
        return {
            "name": "member_action",
            "description": (
                "Execute one CTF investigation action. Return the action kind "
                "and its fields; never claim a flag without evidence."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": list(ACTION_KINDS)},
                    "thought": {"type": "string"},
                    "args": {
                        "type": "object",
                        "additionalProperties": True,
                    },
                },
                "required": ["action"],
                "additionalProperties": True,
            },
        }

    def _semantic_compressor(self):
        """Summarize dropped history with this Member's own model.

        Reusing the Member's configured endpoint keeps compaction inside the
        credentials and rate limits the deployment already granted it. The
        runtime falls back to a deterministic projection if this fails, so a
        summarizer outage never ends a task.
        """
        from backend.agent.compaction import summarize

        runtime = getattr(self.deps, "runtime", None)
        timeout = getattr(runtime, "compaction_timeout", 30)

        def request(prompt: str, dropped: list[dict[str, Any]]) -> str:
            from backend.agent.compaction import fit_history

            rendered = json.dumps(fit_history(dropped, max_bytes=100_000), ensure_ascii=False)
            config = self.adapter.config.model_copy(update={"reasoning_effort": "low"})
            adapter = ConversationAdapter(
                config, max_output_tokens=getattr(runtime, "compaction_max_output_tokens", 2048),
                read_timeout=timeout, turn_timeout=timeout, progress_timeout=timeout,
            )
            result = adapter.turn([{"role": "user", "content": rendered}], prompt, [], lambda _text: None, self._stop)
            compress.last_metadata["usage"] = result.usage
            return result.text

        def compress(messages: list[dict[str, Any]]):
            compress.last_metadata = {"budget_seconds": timeout, "attempts": 1}
            return summarize(messages, request=request,
                             on_degraded=lambda reason: compress.last_metadata.update(degraded_reason=reason))

        compress.last_metadata = {}
        return compress

    def _make_native_runner(
        self,
        tools: list[dict[str, Any]],
        project_id: str,
        intent_id: str,
        *,
        category: str = "",
        skills: list[dict[str, Any]] | None = None,
    ):
        runtime_config = getattr(self.deps, "runtime", None)
        factory = self.deps.competition_conversation_factory
        if factory is not None:
            adapter = factory(self.adapter.config)
        elif callable(getattr(self.adapter, "turn", None)) and callable(
            getattr(self.adapter, "tool_result", None)
        ):
            adapter = self.adapter
        else:
            adapter = ConversationAdapter(
                self.adapter.config,
                max_output_tokens=getattr(runtime_config, "max_output_tokens", 32768),
                read_timeout=getattr(runtime_config, "provider_read_timeout", 300),
                turn_timeout=getattr(runtime_config, "provider_turn_timeout", 900),
                progress_timeout=getattr(runtime_config, "provider_progress_timeout", 300),
            )
        kwargs = {
            "system": build_native_system_prompt(
                self.name, self.role_blurb, skills, category
            ),
            "tools": tools,
            "cancel": self._stop,
            "emit": lambda text: self.deps.logger.llm(
                "stream", self._progress_project_id or "unknown",
                member=self.name, text=text[:2000],
            ),
            "before_turn": lambda runner: self._drain_before_turn(runner, project_id),
            "compressor": self._semantic_compressor(),
            "context_bytes": getattr(runtime_config, "context_bytes", 1_000_000),
            "context_token_limit": getattr(runtime_config, "context_token_limit", 0),
            "compaction_trigger_ratio": getattr(
                runtime_config, "compaction_trigger_ratio", 0.75
            ),
            "max_compactions": self._max_compactions(),
            "max_compactions_per_turn": getattr(
                runtime_config, "max_compactions_per_turn", 3
            ),
            "rotate_after_compactions_without_progress": getattr(
                runtime_config, "rotate_after_compactions_without_progress", 2
            ),
            "keep_recent_messages": getattr(runtime_config, "keep_recent_messages", 8),
            "max_turns": getattr(runtime_config, "max_turns", 0),
            "parallel_safe": is_parallel_safe,
            "is_terminal": is_terminal,
        }
        state_writer = self._state_writer()
        assignment = self.deps.competition_assignment
        if assignment is not None and self.deps.competition_store is not None:
            if category == "pentest":
                from backend.competition.collaboration import seed_board
                with self.deps.db.connect() as conn:
                    seed_board(conn, project_id, self.name)
            return SessionRunner(
                self.deps.competition_store,
                adapter,
                None,
                assignment=assignment,
                **kwargs,
            )
        return AgentRuntime(
            self._make_standalone_writer(project_id, intent_id),
            adapter,
            None,
            state_writer=state_writer,
            state_write_ratio=getattr(runtime_config, "state_write_ratio", 0.85),
            **kwargs,
        )

    def _state_writer(self):
        """T2 handoff: refresh the project's STATE document on demand."""

        callback = getattr(self.deps, "on_state", None)
        if not callable(callback):
            return None

        def write(detail: dict) -> None:
            try:
                callback(detail.get("reason") or "context-ratio")
            except Exception:
                _recovery_logger.debug("state writer failed", exc_info=True)

        return write

    def _max_compactions(self) -> int:
        """Absolute compaction cap for one attempt (0 = no absolute cap).

        The progress-aware rotation guard is the primary brake; this value is
        only a hard ceiling for operators who want one. The legacy environment
        variable still wins so an existing deployment can pin the old value.
        """
        raw = os.environ.get("IPC_MAX_COMPACTIONS_PER_ATTEMPT", "")
        if str(raw).strip():
            try:
                return max(0, int(str(raw).strip()))
            except ValueError:
                pass
        runtime = getattr(self.deps, "runtime", None)
        try:
            return max(0, int(getattr(runtime, "max_compactions", 0) or 0))
        except (TypeError, ValueError):
            return 0

    async def _solve_with_native_session(
        self,
        project_id: str,
        intent_id: str,
        category: str,
        is_initial: bool,
        mcp_session: MCPRegistrySession,
    ) -> SolveResult:
        """Drive a real provider tool-call stream through the durable runner.

        The legacy graph dispatcher remains the side-effect implementation. A
        provider-native call is translated into the same ``MemberAction`` and
        passes through the same lease/flag/WP transactions, so changing the
        conversation surface cannot bypass existing fencing rules.
        """
        if not self._claim(project_id, intent_id):
            self.deps.logger.project(
                "intent_claim_lost", project_id, member=self.name, intent=intent_id
            )
            return SolveResult(status="stalled", steps=0, error="intent lease unavailable")
        await asyncio.to_thread(self._seed_tool_inventory, project_id)
        await asyncio.to_thread(self._prime_tool_context, project_id, intent_id, category)
        state: dict[str, Any] = {
            "steps": 0,
            "graph_actions": [],
            "branch_intents": 0,
            "invalid_actions": 0,
            "budget_exhausted": False,
            "result": None,
            "error": None,
        }
        tool = self._native_action_tool()
        task_budget = max(
            1,
            min(
                getattr(self.deps, "max_steps", 60),
                getattr(self.deps, "max_actions_per_task", 4),
            ),
        )
        try:
            runner = self._make_native_runner(
                tools_for_category(category),
                project_id,
                intent_id,
                category=category,
                skills=self._skill_catalog(category),
            )
        except Exception as exc:
            _recovery_logger.debug('Error handled in _solve_with_native_session', exc_info=True)
            self._release(project_id, intent_id)
            return SolveResult(
                status="failed", steps=0, error=str(exc),
                retryable=False, error_kind="native_setup",
            )
        member = self

        class Executor:
            async def execute(_self, name, arguments, *, idempotency_key):
                del idempotency_key
                try:
                    raw = (
                        action_payload(name, arguments)
                        if name != tool["name"] else dict(arguments or {})
                    )
                except ValueError as exc:
                    state["error"] = str(exc)
                    runner.cancel.set()
                    return {"status": "rejected", "error": state["error"]}
                if name == tool["name"]:
                    nested = raw.pop("args", None)
                    if isinstance(nested, dict):
                        merged = dict(nested)
                        merged.update(raw)
                        raw = merged
                try:
                    action = MemberAction.from_obj(raw)
                except (TypeError, ValueError) as exc:
                    state["error"] = str(exc)
                    runner.cancel.set()
                    return {"status": "invalid_action", "error": str(exc)}
                state["steps"] += 1
                step = state["steps"]
                if not member._heartbeat(project_id, intent_id):
                    state["error"] = "intent lease lost"
                    runner.cancel.set()
                    return {"status": "lease_lost"}
                member._renew_session_writer(runner)
                loop_status = member._record_action_signature(action)
                if loop_status == "warn":
                    member._observe(
                        "[stuckness] repeated native action; switch exploit class or evidence source"
                    )
                if loop_status == "break":
                    member._submit_stall_report(
                        project_id,
                        intent_id,
                        category,
                        step,
                        difficulty_hint="medium",
                        extra_knowledge=["action_signature_repeat"],
                    )
                    member.deps.logger.project(
                        "member_loop_detected", project_id, member=member.name,
                        intent=intent_id, steps=step,
                    )
                    state["result"] = SolveResult(status="stalled", steps=step)
                    runner.cancel.set()
                    return {"status": "loop_detected"}
                member.deps.logger.llm(
                    "native_action", project_id, member=member.name,
                    intent=intent_id, step=step, action=action.kind,
                )
                try:
                    dispatched = await member._dispatch(
                        project_id,
                        intent_id,
                        category,
                        action,
                        step,
                        mcp_session,
                        allow_intent=state["branch_intents"] < 1,
                    )
                except FlagConflictError as exc:
                    state["error"] = str(exc)
                    state["result"] = SolveResult(
                        status="stalled", steps=step, error=str(exc),
                        retryable=False, error_kind="flag_conflict",
                    )
                    member.deps.logger.project(
                        "member_flag_conflict", project_id, member=member.name,
                        intent=intent_id, error=str(exc),
                    )
                    runner.cancel.set()
                    return {"status": "flag_conflict", "error": str(exc)}
                except ValueError as exc:
                    state["error"] = str(exc)
                    state["result"] = SolveResult(
                        status="stalled", steps=step, error=str(exc),
                        retryable=False, error_kind="terminal_validation",
                    )
                    member.deps.logger.project(
                        "member_validation_error", project_id, member=member.name,
                        intent=intent_id, error=str(exc), retryable=False,
                        error_kind="terminal_validation",
                    )
                    runner.cancel.set()
                    return {"status": "validation_error", "error": str(exc)}
                guard_hits = member._guard_check(category, project_id, action, dispatched)
                if guard_hits:
                    from backend.pentest import guard as _guard

                    blocking = _guard.blocking_hits(guard_hits)
                    payload = [
                        {"kind": hit["kind"], "match": hit["match"], "rule": hit["rule"]}
                        for hit in guard_hits[:5]
                    ]
                    if not blocking:
                        member.deps.logger.project(
                            "member_guard_warned", project_id, member=member.name,
                            intent=intent_id, step=step, hits=payload,
                            mode=_guard.answer_mode(),
                        )
                    else:
                        member.deps.logger.project(
                            "member_guard_blocked", project_id, member=member.name,
                            intent=intent_id, step=step, hits=payload,
                        )
                        state["error"] = "guard blocked this action"
                        state["result"] = SolveResult(
                            status="stalled", steps=step,
                            error=member._guard_error(blocking),
                            retryable=False, error_kind="guard_blocked",
                        )
                        runner.cancel.set()
                        return {"status": "guard_blocked", "hits": payload}
                if dispatched.graph_action is not None:
                    state["graph_actions"].append(dispatched.graph_action)
                    if dispatched.graph_action == "intent":
                        state["branch_intents"] += 1
                if dispatched.invalid_action:
                    state["invalid_actions"] += 1
                    if state["invalid_actions"] >= 2:
                        invalid_knowledge = dispatched.invalid_knowledge or []
                        member._submit_stall_report(
                            project_id,
                            intent_id,
                            category,
                            step,
                            difficulty_hint="medium",
                            extra_knowledge=["invalid_action_contract", *invalid_knowledge],
                        )
                        member.deps.logger.project(
                            "member_invalid_action_limit", project_id,
                            member=member.name, intent=intent_id, steps=step,
                        )
                        state["result"] = SolveResult(status="stalled", steps=step)
                        runner.cancel.set()
                else:
                    state["invalid_actions"] = 0
                result = dispatched.result
                if (
                    result is None
                    and not getattr(member.deps, "continuous", False)
                    and state["steps"] >= task_budget
                ):
                    state["budget_exhausted"] = True
                    runner.cancel.set()
                if result is not None:
                    state["result"] = result
                    runner.cancel.set()
                payload: dict[str, Any] = {
                    "status": "ok",
                    "graph_action": dispatched.graph_action,
                    "invalid_action": dispatched.invalid_action,
                    "terminal": result.status if result else None,
                }
                if dispatched.observation:
                    payload["observation"] = dispatched.observation
                if dispatched.process is not None:
                    payload["process"] = dispatched.process
                return payload

        runner.executor = Executor()
        try:
            context = self._build_context(
                project_id, intent_id, category, 0, is_initial, True
            )
            # The native system prompt already carries the skill catalogue;
            # keep the initial context JSON from repeating it.
            context.pop("skills", None)
            if is_initial:
                initial = (
                    f"Begin the {category} challenge for intent {intent_id}. "
                    "Persist useful evidence and choose the next action.\n"
                    + json.dumps(context, ensure_ascii=False)
                )
            else:
                initial = (
                    f"Continue the {category} challenge for intent {intent_id}. "
                    "A previous attempt ended without a verified flag: do not "
                    "repeat an earlier final answer or candidate flag; choose a "
                    "different concrete analysis or exploit action now.\n"
                    + json.dumps(context, ensure_ascii=False)
                )
                try:
                    runner.record_user_message(
                        (
                            f"New assigned intent {intent_id}. The previous attempt "
                            "ended without a verified flag. Do not repeat an earlier "
                            "final answer or candidate flag; choose a different "
                            "concrete analysis or exploit action now."
                        ),
                        event_key=f"session:user:{intent_id}",
                    )
                except (CompetitionConflict, SessionConflict):
                    pass
            native_result = await runner.run_async(initial)
        except ProviderError as exc:
            self._release(project_id, intent_id)
            self.deps.logger.project(
                "member_error", project_id, member=self.name, intent=intent_id,
                error=f"{type(exc).__name__}: {exc}", retryable=exc.retryable,
                error_kind="provider",
            )
            return SolveResult(
                status="failed", steps=state["steps"], error=str(exc),
                retryable=exc.retryable, error_kind="provider",
            )
        except SessionNeedsRebuild as exc:
            self._release(project_id, intent_id)
            self.deps.logger.project(
                "member_session_rebuild_required", project_id, member=self.name,
                intent=intent_id, error=str(exc), reason=exc.reason,
            )
            return SolveResult(
                status="stalled", steps=state["steps"], error=str(exc),
                retryable=True, error_kind="session_rebuild",
            )
        except Exception as exc:
            _recovery_logger.debug('Error handled in _solve_with_native_session', exc_info=True)
            self._release(project_id, intent_id)
            self.deps.logger.project(
                "member_error", project_id, member=self.name, intent=intent_id,
                error=f"{type(exc).__name__}: {exc}", retryable=True,
                error_kind="native_runtime",
            )
            return SolveResult(
                status="failed", steps=state["steps"], error=str(exc),
                retryable=True, error_kind="native_runtime",
            )
        if state["result"] is not None:
            self._release(project_id, intent_id)
            return state["result"]
        if native_result.status == "rotate":
            rotation = dict(getattr(runner, "rotation_requested", {}) or {})
            self._release(project_id, intent_id)
            self.deps.logger.project(
                "member_session_rotation_requested",
                project_id,
                member=self.name,
                intent=intent_id,
                steps=state["steps"],
                reason=rotation.get("reason"),
                compactions=rotation.get("compactions"),
                without_progress=rotation.get("without_progress"),
            )
            return SolveResult(
                status="rotate",
                steps=state["steps"],
                error="compaction produced no new evidence; rotate the seat",
                retryable=True,
                error_kind="no_progress",
            )
        if state["error"]:
            self._release(project_id, intent_id)
            return SolveResult(
                status="stalled", steps=state["steps"], error=state["error"],
            )
        if state["budget_exhausted"]:
            if not state["graph_actions"]:
                self._submit_stall_report(
                    project_id, intent_id, category, state["steps"]
                )
            self._release(project_id, intent_id)
            status = "done" if state["graph_actions"] else "stalled"
            self.deps.logger.project(
                "member_task_finished", project_id, member=self.name,
                intent=intent_id, status=status, steps=state["steps"],
                runtime="provider-native",
            )
            return SolveResult(status=status, steps=state["steps"])
        if self._stop.is_set():
            self._release(project_id, intent_id)
            return SolveResult(status="stopped", steps=state["steps"])
        status = "done" if state["graph_actions"] or native_result.status == "idle" else "stalled"
        if state["error"]:
            status = "stalled"
        if status == "done" and not state["graph_actions"]:
            self._conclude_with_description(
                project_id,
                intent_id,
                "member reported no further actions for this intent",
            )
        self._release(project_id, intent_id)
        self.deps.logger.project(
            "member_task_finished", project_id, member=self.name,
            intent=intent_id, status=status, steps=state["steps"],
            runtime="provider-native",
        )
        return SolveResult(
            status=status, steps=state["steps"], error=state["error"]
        )

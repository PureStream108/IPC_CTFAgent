from __future__ import annotations

import asyncio
import threading
import uuid
from collections import deque
from contextlib import suppress
from typing import Any

from backend.competition.runtime import SessionRunner
from backend.competition.transport import ReconSubscriber
from backend.mcp.mcp_client import MCPRegistryTarget
from backend.members.adapters import BaseAdapter
from backend.members.execution.context import MemberContextMixin
from backend.members.execution.dispatch import MemberDispatchMixin
from backend.members.execution.environment import MemberEnvironmentMixin
from backend.members.execution.jobs import MemberJobsMixin
from backend.members.execution.legacy import LegacyExecutionMixin
from backend.members.execution.native import NativeExecutionMixin
from backend.members.execution.progress import MemberProgressMixin
from backend.members.execution.reporting import MemberReportingMixin
from backend.members.execution.sessions import MemberSessionsMixin
from backend.members.execution.support import (
    _CLI_PROBE_TOOLS as _CLI_PROBE_TOOLS,
    _COMMAND_NOT_FOUND_RE as _COMMAND_NOT_FOUND_RE,
    _INSTALL_TIMEOUT as _INSTALL_TIMEOUT,
    _LOCAL_WEBUI_URL_RE as _LOCAL_WEBUI_URL_RE,
    _MARKDOWN_HEADING_RE as _MARKDOWN_HEADING_RE,
    _PORT_FLAG_RE as _PORT_FLAG_RE,
    _WEBUI_HINT_RE as _WEBUI_HINT_RE,
    _WINDOWS_COMMAND_NOT_FOUND_RE as _WINDOWS_COMMAND_NOT_FOUND_RE,
    LIST_TOOLS_BUDGET as LIST_TOOLS_BUDGET,
    LIST_TOOLS_MAX_PAGE as LIST_TOOLS_MAX_PAGE,
    LIST_TOOLS_PAGE_SIZE as LIST_TOOLS_PAGE_SIZE,
    MCP_OUTPUT_BUDGET as MCP_OUTPUT_BUDGET,
    MEMBER_LEGACY_DRIVER as MEMBER_LEGACY_DRIVER,
    MEMBER_OBSERVE_BUDGET as MEMBER_OBSERVE_BUDGET,
    MEMBER_RESTORE_BUDGET as MEMBER_RESTORE_BUDGET,
    MEMORY_GET_BUDGET as MEMORY_GET_BUDGET,
    PROGRESS_SAVE_INTERVAL as PROGRESS_SAVE_INTERVAL,
    SKILL_ERROR_BUDGET as SKILL_ERROR_BUDGET,
    SKILL_TOC_MAX_HEADINGS as SKILL_TOC_MAX_HEADINGS,
    SKILLS_HINT as SKILLS_HINT,
    TOOL_LOOKUP_BUDGET as TOOL_LOOKUP_BUDGET,
    DispatchResult as DispatchResult,
    MemberDeps as MemberDeps,
    SolveResult as SolveResult,
    _IntentLeaseLost as _IntentLeaseLost,
    _recovery_logger as _recovery_logger,
    build_native_system_prompt as build_native_system_prompt,
    markdown_headings as markdown_headings,
    render_skills_block as render_skills_block,
)
from backend.members.execution.tools import MemberKnowledgeToolsMixin
from backend.tools.tool_mcp import build_category_tools_mcp, build_tool_search_mcp


class BaseMember(
    LegacyExecutionMixin,
    NativeExecutionMixin,
    MemberSessionsMixin,
    MemberDispatchMixin,
    MemberProgressMixin,
    MemberJobsMixin,
    MemberEnvironmentMixin,
    MemberKnowledgeToolsMixin,
    MemberReportingMixin,
    MemberContextMixin,
):
    """Shared Member entry point; capabilities use this instance's deps and locks."""

    role_blurb = "a versatile CTF solver"

    def __init__(self, name: str, adapter: BaseAdapter, deps: MemberDeps):
        self.name = name
        self.adapter = adapter
        self.deps = deps
        self._stop = threading.Event()
        self.observations: list[str] = []
        self._recent_action_sigs: deque[str] = deque(maxlen=12)
        self._pending_bumps: list[str] = []
        # Plan VI: facts are pushed to this member at turn boundaries.  The
        # queue only holds not-yet-injected facts; the injected set mirrors
        # the checkpoint so a re-dispatch does not repeat old facts.
        self.pending_facts: list[dict[str, str]] = []
        self.injected_fact_ids: set[str] = set()
        self._facts_snapshot_done = False
        self._plans_injected_seq = 0
        self._plans_injected_version = ()
        self._plan_task = None
        self._plan_graph_actions = False
        self._plan_repeats: set[str] = set()
        self._tool_availability: dict[str, bool] | None = None
        self._missing_tool_counts: dict[str, int] = {}
        self._state_lock = threading.Lock()
        self._progress_path: str | None = None
        self._progress_project_id: str | None = None
        self._progress_intent_id: str | None = None
        self._standalone_session_id: str | None = None
        self._job_session_cache: str | None = None
        self._progress_save_error_reported = False
        self._progress_saved_at = 0.0
        self._progress_pending = False
        self._session_runner: SessionRunner | None = None
        self._recon_subscriber: ReconSubscriber | None = None
        self._session_recording_failed = False
        self._job_service: Any | None = None
        configure_output = getattr(getattr(deps, "sandbox", None), "configure_output", None)
        if callable(configure_output):
            configure_output(getattr(getattr(deps, "runtime", None), "tool_output_bytes", 16384))

    def stop(self) -> None:
        self._stop.set()
        if self._recon_subscriber is not None:
            self._recon_subscriber.close()
            self._recon_subscriber = None

    def _competition_recon(self) -> ReconSubscriber | None:
        if self._recon_subscriber is not None:
            return self._recon_subscriber
        d = self.deps
        standalone_id = getattr(self, "_standalone_session_id", None)
        if standalone_id and getattr(d, "competition_assignment", None) is None:
            from backend.competition.store import CompetitionStore
            store = CompetitionStore(d.db)
            self._recon_subscriber = ReconSubscriber(
                None, self._progress_project_id, session_id=standalone_id,
                replay=store.replay_messages, advance=store.advance_message_cursor,
            )
            return self._recon_subscriber
        if (
            getattr(d, "competition_assignment", None) is None
            or getattr(d, "competition_recon_replay", None) is None
            or getattr(d, "competition_recon_advance", None) is None
        ):
            return None
        assignment = d.competition_assignment
        self._recon_subscriber = ReconSubscriber(
            getattr(d, "competition_recon_endpoint", None),
            str(assignment["challenge_id"]),
            session_id=str(assignment["session_id"]),
            replay=d.competition_recon_replay,
            advance=d.competition_recon_advance,
        )
        return self._recon_subscriber

    def solve(self, project_id: str, intent_id: str, category: str, is_initial: bool = False) -> SolveResult:
        """Synchronous compatibility entry point for non-async callers."""

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(self.solve_async(project_id, intent_id, category, is_initial))
        raise RuntimeError("solve() cannot run inside an event loop; await solve_async() instead")

    async def solve_async(
        self,
        project_id: str,
        intent_id: str,
        category: str,
        is_initial: bool = False,
    ) -> SolveResult:
        self._skill_catalog_cache = None
        assignment = self.deps.competition_assignment
        store = self.deps.competition_store
        self._plan_graph_actions = False
        self._plan_repeats = set()
        self._plan_steps = 0
        self._plan_task = None
        if assignment is not None and callable(getattr(store, "begin_plan_task", None)):
            self._plan_task = await asyncio.to_thread(store.begin_plan_task, assignment, uuid.uuid4().hex, intent_id)
        result = None
        try:
            available_mcps = self._available_mcp_names()
            category_tools = build_category_tools_mcp(
                self.deps.registry, category, available_mcps=available_mcps,
            )
            tool_search = build_tool_search_mcp(self.deps.registry, available_mcps=available_mcps)
            extra_mcps: dict[str, MCPRegistryTarget] = {"tools": category_tools, "tool_search": tool_search}
            async with self.deps.mcps.session(extra_mcps) as mcp_session:
                result = await self._solve_with_mcp(
                    project_id,
                    intent_id,
                    category,
                    is_initial,
                    mcp_session,
                )
                return result
        finally:
            if self._plan_task is not None:
                from backend.competition.store import CompetitionConflict
                try:
                    await asyncio.to_thread(store.finish_plan_task, assignment, self._plan_task,
                                            steps=result.steps if result else self._plan_steps,
                                            graph_actions=self._plan_graph_actions,
                                            repeated_paths=self._plan_repeats,
                                            status=result.status if result else "failed",
                                            error_kind=result.error_kind if result else "setup")
                except CompetitionConflict:
                    pass  # a cancelled/stale writer cannot change the plan ledger
                except Exception:
                    _recovery_logger.exception("plan task notification failed for %s", self._plan_task["task_id"])
            with suppress(Exception):
                await asyncio.to_thread(self._flush_progress)

    def _native_competition_enabled(self) -> bool:
        config = getattr(self.adapter, "config", None)
        return bool(
            self.deps.competition_native
            and self.deps.competition_store is not None
            and self.deps.competition_assignment is not None
            and config is not None
            and getattr(config, "api_format", "mock") != "mock"
        )

    def _streaming_enabled(self) -> tuple[bool, str]:
        """Choose the driving loop: provider-native streaming or legacy fallback.

        The streaming loop is the default everywhere it can run: competition
        seats (unchanged P3 gate), standalone projects with a real provider,
        and mock adapters that expose the streaming ``turn`` surface. The
        legacy ``decide()`` loop remains only for adapters without that surface
        or when :data:`MEMBER_LEGACY_DRIVER` pins the rollback path; the reason
        is returned so the caller can log which path was taken and why.
        """
        if self._native_competition_enabled():
            return True, "competition_native"
        if MEMBER_LEGACY_DRIVER:
            return False, "feature_flag"
        config = getattr(self.adapter, "config", None)
        api_format = getattr(config, "api_format", "mock") if config is not None else "mock"
        if api_format == "mock":
            if callable(getattr(self.adapter, "turn", None)):
                return True, "mock_stream"
            return False, "adapter_without_turn_surface"
        return True, "provider_native"

    TOOL_RESULT_KEYS = (
        "ok", "exit_code", "timed_out", "truncated", "artifact", "error_code", "hint",
    )

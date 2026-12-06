from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any

from backend.agent.runtime import (
    AgentRuntime,
    AssignmentSessionWriter,
    SessionResult,
    ToolExecutor,
)
from backend.competition.conversation import ConversationAdapter

__all__ = ["SessionResult", "SessionRunner", "ToolExecutor"]


class SessionRunner(AgentRuntime):
    """An :class:`AgentRuntime` fenced by a competition solver assignment."""

    def __init__(
        self,
        store,
        adapter: ConversationAdapter | None,
        executor: ToolExecutor | None,
        *,
        assignment: dict,
        system: str,
        tools: list[dict[str, Any]],
        cancel: threading.Event | None = None,
        emit: Callable[[str], None] | None = None,
        compressor: Callable[[list[dict[str, Any]]], tuple[str, list[dict[str, Any]]]] | None = None,
        before_turn: Callable[[SessionRunner], list[dict[str, Any]]] | None = None,
        context_bytes: int = 1_000_000,
        repeated_batch_limit: int = 8,
        truncation_retry_limit: int = 3,
        max_turns: int = 0,
        context_token_limit: int = 0,
        compaction_trigger_ratio: float = 0.75,
        max_compactions: int = 0,
        max_compactions_per_turn: int = 3,
        rotate_after_compactions_without_progress: int = 0,
        progress_probe: Callable[[str, dict[str, Any], Any], bool] | None = None,
        calibration: float = 1.0,
        keep_recent_messages: int = 8,
        parallel_safe: Callable[[str], bool] | None = None,
        is_terminal: Callable[[str], bool] | None = None,
    ) -> None:
        super().__init__(
            AssignmentSessionWriter(store, assignment),
            adapter,
            executor,
            system=system,
            tools=tools,
            cancel=cancel,
            emit=emit,
            compressor=compressor,
            before_turn=before_turn,
            context_bytes=context_bytes,
            repeated_batch_limit=repeated_batch_limit,
            truncation_retry_limit=truncation_retry_limit,
            max_turns=max_turns,
            context_token_limit=context_token_limit,
            compaction_trigger_ratio=compaction_trigger_ratio,
            max_compactions=max_compactions,
            max_compactions_per_turn=max_compactions_per_turn,
            rotate_after_compactions_without_progress=rotate_after_compactions_without_progress,
            progress_probe=progress_probe,
            calibration=calibration,
            keep_recent_messages=keep_recent_messages,
            parallel_safe=parallel_safe,
            is_terminal=is_terminal,
        )

    @property
    def store(self):
        return self.writer.store

    @property
    def assignment(self) -> dict:
        return self.writer.assignment

from __future__ import annotations

import logging
from dataclasses import dataclass

_recovery_logger = logging.getLogger("backend.core.orchestrator")


@dataclass(slots=True)
class ReasonCheckpoint:
    fact_count: int
    hint_count: int
    open_intent_count: int


@dataclass(slots=True)
class IntentLease:
    worker: str
    owner: str
    token: str


class PostprocessLeaseLost(RuntimeError):
    pass

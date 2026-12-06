from __future__ import annotations

import json
import re
import time

from backend.blackboard import edge_store
from backend.core.validation import InputValidationError
from backend.members.execution.support import (
    MEMBER_RESTORE_BUDGET,
    _recovery_logger,
)
from backend.sandbox.output import clip


class MemberProgressMixin:
    """Intent leases, checkpoint restore and throttled progress persistence.

    Uses the facade-owned state and locks; do not instantiate separately.
    """

    def _claim(self, project_id, intent_id) -> bool:
        if self.deps.lease_owner is None:
            self.deps.lease_owner = self.name
        with self.deps.db.connect() as conn:
            token = edge_store.claim_intent(
                conn,
                project_id,
                intent_id,
                self.name,
                lease_owner=self.deps.lease_owner,
                lease_token=self.deps.lease_token,
            )
        if token:
            self.deps.lease_token = token
            if self._plan_task is not None and intent_id not in self._plan_task["claimed_intents"]:
                self._plan_task["claimed_intents"].append(intent_id)
            return True
        return False

    def _heartbeat(self, project_id, intent_id) -> bool:
        """Renew the assigned intent and report whether this worker is fenced in.

        Returning ``False`` for a missing/concluded intent, an expired lease, or
        a database failure lets the solve loop stop before dispatching a model
        action.  The fencing token check lives in ``claim_intent``; merely
        seeing the same worker name is not sufficient because a replacement
        worker may have reclaimed the intent.
        """

        try:
            with self.deps.db.connect() as conn:
                row = edge_store.get_intent(conn, project_id, intent_id)
                if row is None or row["to_fact_id"] is not None:
                    return False
                token = edge_store.claim_intent(
                    conn,
                    project_id,
                    intent_id,
                    self.name,
                    lease_owner=self.deps.lease_owner,
                    lease_token=self.deps.lease_token,
                )
            if token:
                self.deps.lease_token = token
                return True
        except Exception as exc:
            _recovery_logger.debug('Error handled in _heartbeat', exc_info=True)
            self.deps.logger.project(
                "intent_heartbeat_failed",
                project_id,
                member=self.name,
                intent=intent_id,
                error=f"{type(exc).__name__}: {exc}",
            )
        return False

    def _release(self, project_id, intent_id):
        with self.deps.db.connect() as conn:
            row = edge_store.get_intent(conn, project_id, intent_id)
            if row is not None and row["to_fact_id"] is None and row["worker"] == self.name:
                edge_store.release_intent(
                    conn,
                    project_id,
                    intent_id,
                    lease_owner=self.deps.lease_owner,
                    lease_token=self.deps.lease_token,
                    worker=self.name,
                )
        self.deps.lease_token = None

    def _restore_progress(self, project_id: str, intent_id: str) -> None:
        """Load observations and the injected-fact id set from the checkpoint.

        The plan VI format is {"observations": [...], "injected_fact_ids":
        [...]}.  An older checkpoint is a bare JSON list of observations and
        is migrated in place on the next save; a missing injected key means
        the member starts with an empty set, so the first re-dispatch injects
        the whole snapshot once (idempotent, plan VI 6.3).
        """
        safe_intent = re.sub(r"[^A-Za-z0-9_.-]+", "_", intent_id).strip("._") or "intent"
        self._progress_path = f".ipc/progress/{safe_intent}.json"
        self._progress_project_id = project_id
        self._progress_intent_id = intent_id
        self._progress_save_error_reported = False
        self.observations = []
        self.injected_fact_ids = set()
        self._facts_snapshot_done = False
        self._plans_injected_seq = 0
        self._plans_injected_version = ()
        try:
            raw = self.deps.sandbox.read_file(self._progress_path)
            parsed = json.loads(raw) if raw else None
            if parsed is None:
                observations: object = []
                injected: object = []
            elif isinstance(parsed, list):
                observations, injected = parsed, []  # pre-plan-VI checkpoint
            elif isinstance(parsed, dict):
                observations = parsed.get("observations") or []
                injected = parsed.get("injected_fact_ids") or []
                self._plans_injected_seq = int(parsed.get("plans_injected_seq") or 0)
                self._plans_injected_version = tuple(tuple(v) for v in parsed.get("plans_injected_version") or [])
            else:
                raise InputValidationError(
                    "progress checkpoint must be a JSON array or object"
                )
            if not isinstance(observations, list):
                raise InputValidationError(
                    "progress checkpoint observations must be a JSON array"
                )
            self.observations = [
                clip(
                    str(item),
                    MEMBER_RESTORE_BUDGET,
                    hint="re-read the original source for the full observation",
                )
                for item in observations
                if str(item).strip()
            ][-8:]
            if isinstance(injected, list):
                self.injected_fact_ids = {
                    fact_id
                    for fact_id in (str(item).strip() for item in injected)
                    if fact_id
                }
        except Exception as exc:
            _recovery_logger.debug('Error handled in _restore_progress', exc_info=True)
            self.deps.logger.project(
                "member_progress_restore_failed",
                project_id,
                member=self.name,
                intent=intent_id,
                error=f"{type(exc).__name__}: {exc}",
            )
            self.observations = []
            self.injected_fact_ids = set()
            return
        if self.observations or self.injected_fact_ids:
            self.deps.logger.project(
                "member_progress_restored",
                project_id,
                member=self.name,
                intent=intent_id,
                observations=len(self.observations),
                injected_facts=len(self.injected_fact_ids),
            )

    def _persist_progress(self) -> None:
        if self._progress_path is None:
            return
        try:
            # Plan VI checkpoint: observations plus the fact ids already
            # injected into this session's prompt.  Sorted so the file is
            # deterministic and diffable.
            with self._state_lock:
                injected_fact_ids = sorted(self.injected_fact_ids)
            self.deps.sandbox.write_file(
                self._progress_path,
                json.dumps(
                    {
                        "observations": self.observations[-8:],
                        "injected_fact_ids": injected_fact_ids,
                        "plans_injected_seq": self._plans_injected_seq,
                        "plans_injected_version": self._plans_injected_version,
                    },
                    ensure_ascii=False,
                ),
            )
        except Exception as exc:
            _recovery_logger.debug('Error handled in _persist_progress', exc_info=True)
            if self._container_gone(exc):
                self._progress_save_error_reported = True
                self.deps.logger.project(
                    "member_progress_save_skipped",
                    self._progress_project_id or "system",
                    member=self.name,
                    level="debug",
                    reason="container_not_running",
                )
                return
            if self._progress_save_error_reported:
                return
            self._progress_save_error_reported = True
            self.deps.logger.project(
                "member_progress_save_failed",
                self._progress_project_id or "system",
                member=self.name,
                error=f"{type(exc).__name__}: {exc}",
            )

    def _flush_progress(self) -> None:
        """Write the coalesced checkpoint; called once when the task ends."""
        if not self._progress_pending:
            return
        self._progress_saved_at = time.monotonic()
        self._progress_pending = False
        self._persist_progress()

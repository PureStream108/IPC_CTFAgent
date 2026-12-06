from __future__ import annotations

import sys
import threading
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from time import monotonic
from typing import Any

from psycopg.errors import UndefinedColumn, UndefinedTable

from backend.blackboard import edge_store, graph_store
from backend.core.curator import SugiliteCurator
from backend.core.diamond import Diamond
from backend.core.lifecycle import Lifecycle
from backend.core.orchestration.completion import ProjectCompletionMixin
from backend.core.orchestration.dispatch import ProjectDispatchMixin
from backend.core.orchestration.leases import OrchestrationLeasesMixin
from backend.core.orchestration.members import MemberCoordinationMixin
from backend.core.orchestration.parking import ProjectParkingMixin
from backend.core.orchestration.pentest import PentestOrchestrationMixin
from backend.core.orchestration.projects import ProjectLifecycleMixin
from backend.core.orchestration.support import (
    IntentLease as IntentLease,
    PostprocessLeaseLost as PostprocessLeaseLost,
    ReasonCheckpoint as ReasonCheckpoint,
    _recovery_logger as _recovery_logger,
)
from backend.core.postprocess_store import recover_expired_jobs
from backend.core.project_manager import ProjectManager
from backend.core.resource_manager import ResourceManager


class Orchestrator(
    ProjectLifecycleMixin,
    OrchestrationLeasesMixin,
    MemberCoordinationMixin,
    ProjectParkingMixin,
    ProjectCompletionMixin,
    PentestOrchestrationMixin,
    ProjectDispatchMixin,
):
    """Own scheduler state and assemble project, Member and Pentest capabilities."""

    _MEMBER_RETRY_DELAYS = (10, 30, 90, 300)

    _MAX_CONSECUTIVE_STALLS = 3

    _STALL_DEFER_SECONDS = 180

    _POSTPROCESS_LEASE_SECONDS = 120

    _VERDICT_MAX_UNKNOWN_ATTEMPTS = 3

    def __init__(self, state, max_workers: int | None = None, scripts: dict | None = None):
        self.state = state
        self.diamond = Diamond(state.db, state.config, state.logger)
        self.lifecycle = Lifecycle(state.db)
        self.resources = ResourceManager(state.limiter, state.pool)
        self.projects = ProjectManager(state.projects_dir, state.network)
        member_workers = max_workers or max(
            4,
            state.config.limits.max_concurrent_tasks
            * state.config.runtime.max_members_per_report,
        )
        self.executor = ThreadPoolExecutor(
            max_workers=member_workers,
            thread_name_prefix="ipc-member",
        )
        self.startup_executor = ThreadPoolExecutor(
            max_workers=max(1, min(state.config.limits.max_concurrent_tasks, 8)),
            thread_name_prefix="ipc-startup",
        )
        self._members: dict[str, dict[str, Any]] = {}
        self._reserved_members: set[str] = set()
        self._futures: dict[str, list] = {}
        self._task_index: dict[tuple[str, str], Any] = {}
        self._completing: set[str] = set()
        self._reason_checkpoints: dict[str, ReasonCheckpoint] = {}
        self._pending_projects: deque[str] = deque()
        self._pending_project_ids: set[str] = set()
        self._startup_project_ids: set[str] = set()
        self._startup_futures: dict[str, Any] = {}
        self._member_failure_counts: dict[tuple[str, str], int] = {}
        self._member_retry_not_before: dict[tuple[str, str], float] = {}
        self._member_stall_counts: dict[tuple[str, str], int] = {}
        self._project_leases: dict[str, str] = {}
        self._engine_leases: dict[str, tuple[str, str, int]] = {}
        self._engine_owner = f"{state.instance_id}:legacy"
        self._intent_leases: dict[tuple[str, str], IntentLease] = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._loop_thread: threading.Thread | None = None
        self._postprocess_future: Any | None = None
        self._verdict_unknown_attempts: dict[str, int] = {}
        self._verdict_deferred_logged: set[str] = set()
        self._legacy_block_counts: dict[tuple[str, str, str], int] = {}
        self._legacy_block_next_log: dict[tuple[str, str, str], float] = {}
        self._legacy_block_emitted_counts: dict[tuple[str, str, str], int] = {}
        self._pentest_upgrades: dict[str, datetime] = {}
        # Set once the hosting run has finished and the pentest side has been
        # drained; from then on the pentest tick is a no-op.
        self._pentest_finished = False
        self._pentest_state_seq = 0
        self._curators: dict[str, SugiliteCurator] = {}
        self._throttle_counts: dict[tuple[str, str], int] = {}
        self._throttle_next_log: dict[tuple[str, str], float] = {}
        self._throttle_emitted: dict[tuple[str, str], int] = {}
        # Park lifecycle (plan IV). A park bumps the project epoch so a startup
        # future submitted before the park cannot resurrect the project; the
        # settle checks are tick-driven so park never sleeps inside a caller.
        self._park_epochs: dict[str, int] = {}
        self._park_settle_checks: dict[str, dict[str, Any]] = {}
        self._reap_last_scan = 0.0
        self.scripts = scripts or {}

    def start(self) -> None:
        if self._loop_thread and self._loop_thread.is_alive():
            return
        self._stop.clear()
        self._loop_thread = threading.Thread(target=self._run_loop, name="ipc-orchestrator", daemon=True)
        self._loop_thread.start()

    def shutdown(self) -> None:
        self._stop.set()
        self._stop_members()
        with self._lock:
            curators = list(getattr(self, "_curators", {}).values())
            if hasattr(self, "_curators"):
                self._curators.clear()
        for curator in curators:
            curator.close()
        if self._loop_thread and self._loop_thread.is_alive():
            self._loop_thread.join()

        self.startup_executor.shutdown(wait=True, cancel_futures=True)
        self._stop_members()
        self.executor.shutdown(wait=True, cancel_futures=True)
        with self._lock:
            engine_projects = list(getattr(self, "_engine_leases", {}))
        for project_id in engine_projects:
            self._release_project_engine_lease(project_id)

    def _stop_members(self) -> None:
        with self._lock:
            members = [m for proj in self._members.values() for m in proj.values()]
        for m in members:
            m.stop()

    def _run_loop(self) -> None:
        interval = max(1, self.state.config.runtime.interval)
        while not self._stop.is_set():
            try:
                self._tick()
            except Exception as exc:
                _recovery_logger.debug('Error handled in _run_loop', exc_info=True)
                try:
                    self.state.logger.project("scheduler_error", "system", error=str(exc))
                except Exception:
                    _recovery_logger.debug('Error handled in _run_loop', exc_info=True)
                    print(f"[ipc-orchestrator] tick failed: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
            self._stop.wait(interval)

    def _tick(self) -> None:
        self._heartbeat_project_leases()
        self._heartbeat_intent_leases()
        self._reconcile_resources()
        self._drain_pending_projects()
        self._process_park_settle_checks()
        with self.state.db.connect() as conn:
            graph_store.expire_reason_leases(conn, self.state.config.runtime.reason_timeout)
            edge_store.expire_workers(conn, self.state.config.runtime.intent_timeout)
            recover_expired_jobs(conn)
        self._dispatch_postprocess()
        self._reap_finished_futures()
        with self.state.db.connect() as conn:
            summaries = graph_store.project_summaries(conn)
            competition_projects, competition_terminal_projects = (
                self._competition_project_ownership(conn)
            )
        if monotonic() - self._reap_last_scan >= 15:
            self._reap_last_scan = monotonic()
            try:
                self._reap_idle_projects(summaries)
            except Exception as exc:
                _recovery_logger.debug("Error handled in _reap_idle_projects", exc_info=True)
                self.state.logger.project("scheduler_error", "system", error=str(exc))
        self._tick_curators(summaries)
        self._initialize_reason_checkpoints(summaries)
        pentest_mode = self._pentest_mode()
        platform_linked: set[str] = set()
        if pentest_mode:
            pentest_ids = [s.id for s in summaries if s.category == "pentest"]
            if pentest_ids:
                with self.state.db.connect() as conn:
                    try:
                        platform_linked = {
                            row["project_id"]
                            for row in conn.execute(
                                "SELECT DISTINCT project_id FROM competition_challenges "
                                "WHERE project_id = ANY(%s)",
                                (pentest_ids,),
                            ).fetchall()
                        }
                    except (UndefinedTable, UndefinedColumn):
                        _recovery_logger.debug("competition linkage read degraded", exc_info=True)
        for summary in summaries:
            if self._is_parked(summary):
                continue
            if (
                pentest_mode
                and summary.category == "pentest"
                and summary.id not in competition_projects
                and summary.id not in platform_linked
            ):
                continue
            if summary.status == "completed":
                with self._lock:
                    needs_cleanup = summary.runtime_phase != "completed" or summary.id in self._project_leases or any(not member._stop.is_set() for member in self._members.get(summary.id, {}).values())
                if needs_cleanup:
                    self.stop_project(summary.id)
                continue
            if summary.id in competition_projects:
                if summary.status == "running" and not self._startup_in_progress(summary.id):
                    try:
                        self._dispatch_project(summary.id)
                    except Exception as exc:
                        _recovery_logger.debug('Error handled in _tick', exc_info=True)
                        self.state.logger.project("scheduler_error", summary.id, error=str(exc))
                continue
            if summary.id in competition_terminal_projects:
                continue
            if summary.status == "flag_found":
                if self._ensure_project_lease(summary.id):
                    self.state.logger.project(
                        "flag_verification_recovered",
                        summary.id,
                        instance=self.state.instance_id,
                    )
                    self.on_flag_found(summary.id)
                continue
            if summary.status != "running":
                continue
            with self._lock:
                owned_before = summary.id in self._project_leases
            if not self._ensure_project_lease(summary.id):
                continue
            if not owned_before:
                self._schedule_running_recovery(summary.id)
                continue
            if self._startup_in_progress(summary.id):
                continue
            if not self._acquire_task(summary.id):
                self._queue_project(summary.id)
                continue
            try:
                self._dispatch_project(summary.id)
            except Exception as exc:
                _recovery_logger.debug('Error handled in _tick', exc_info=True)
                self._mark_project_startup_failure(
                    summary.id,
                    exc,
                    event="project_dispatch_failed",
                )
        if pentest_mode:
            try:
                self._tick_pentest(summaries)
            except Exception as exc:
                _recovery_logger.debug("Error handled in _tick_pentest", exc_info=True)
                self.state.logger.project("scheduler_error", "system", error=str(exc))

    @staticmethod
    def _is_parked(summary) -> bool:
        return str(getattr(summary, "runtime_phase", "") or "") == "parked"

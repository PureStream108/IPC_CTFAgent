from __future__ import annotations

import os
import sys
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from datetime import datetime, timezone
from typing import Any

from backend.competition.services.artifacts import CompetitionArtifactsMixin
from backend.competition.services.instance_cleanup import InstanceCleanupMixin
from backend.competition.services.instances import InstanceAllocationMixin
from backend.competition.services.lifecycle import RunLifecycleMixin
from backend.competition.services.planning import CompetitionPlanningMixin
from backend.competition.services.recovery import SeatRecoveryMixin
from backend.competition.services.runs import RunControlMixin
from backend.competition.services.scheduling import CompetitionSchedulingMixin
from backend.competition.services.submissions import CompetitionSubmissionsMixin
from backend.competition.services.support import (
    PARK_DIGEST_SYSTEM_PROMPT as PARK_DIGEST_SYSTEM_PROMPT,
    TERMINAL_RUN_STATES as TERMINAL_RUN_STATES,
    _env_int as _env_int,
    _fallback_park_digest as _fallback_park_digest,
    _recovery_logger as _recovery_logger,
    _safe_member_config as _safe_member_config,
    _select_discovered as _select_discovered,
    _selected_external_ids as _selected_external_ids,
    _timestamp as _timestamp,
    hint_at_attempt as hint_at_attempt,
    hint_min_remaining_minutes as hint_min_remaining_minutes,
    park_digests_enabled as park_digests_enabled,
    writeups_enabled as writeups_enabled,
)
from backend.competition.store import CompetitionStore
from backend.competition.transport import Envelope, PairCoordinator, ReconPublisher
from backend.ops.models import PlatformWorkflowSpec
from backend.ops.service import OpsAgentService


class CompetitionService(
    CompetitionPlanningMixin,
    RunControlMixin,
    RunLifecycleMixin,
    InstanceCleanupMixin,
    InstanceAllocationMixin,
    SeatRecoveryMixin,
    CompetitionSchedulingMixin,
    CompetitionArtifactsMixin,
    CompetitionSubmissionsMixin,
):
    """Persistent competition coordinator.

    Network and model work always happens outside store transactions.  A run
    lease ensures only one application process performs periodic work, while
    the database still rechecks every assignment and submission transition.
    """

    def __init__(
        self,
        state,
        *,
        sync_interval: int | None = None,
        tick_interval: float = 1.0,
        platform_factory: Callable[[str, PlatformWorkflowSpec], Any] | None = None,
        ops_service: OpsAgentService | None = None,
    ):
        self.state = state
        self.store = CompetitionStore(state.db)
        self.watch_config = getattr(getattr(state, "config", None), "watch", None)
        # A run re-syncs its platform on this cadence, which is what lets it
        # import challenges published after Start.  The deployment decides how
        # impatient that should be; 120s is the historical default.
        configured = int(getattr(self.watch_config, "sync_seconds", 0) or 0)
        self.sync_interval = max(5, sync_interval if sync_interval is not None else (configured or 120))
        self.watcher = None
        self.tick_interval = max(0.1, tick_interval)
        self.owner = f"{state.instance_id}:competition"
        self.engine_owner = self.owner
        state.competition_engine_owner = self.engine_owner
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._supervisor: threading.Thread | None = None
        self._start_lock = threading.Lock()
        self._tick_lock = threading.Lock()
        self._starting_projects: set[str] = set()
        self._starting_members: set[tuple[str, str]] = set()
        self._pair: PairCoordinator | None = None
        self._recon: ReconPublisher | None = None
        self._recon_endpoint: str | None = None
        self._platform_factory = platform_factory
        self._ops_service = ops_service
        self._wp_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="ipc-wp")
        self._wp_futures: dict[str, Any] = {}
        self._digest_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ipc-park-digest")
        self._digest_futures: dict[str, Any] = {}
        # Container teardown and lookahead are slow platform calls: they run off
        # the tick thread, bounded, so one closing target never stalls the
        # scheduler that could be starting the next one.
        self._stop_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="ipc-instance-stop")
        self._prestart_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="ipc-prestart")
        self._prestart_futures: dict[tuple[str, str], Any] = {}
        self._slot_free_at: dict[str, float] = {}
        self.park_digests_enabled = park_digests_enabled()
        # The handoff must be durable before the challenge becomes ready again;
        # waiting for a slow model call is capped here and the deterministic
        # template takes over, so a park never hangs the tick.
        self.park_digest_timeout = float(
            _env_int("IPC_PARK_DIGEST_TIMEOUT", 90, 5, 600)
        )
        self.hint_at_attempt = hint_at_attempt()
        self.hint_min_remaining_minutes = hint_min_remaining_minutes()
        self._instance_capability_warnings: set[tuple[str, str]] = set()
        self._published_instance_entries: set[tuple[str, str, str, int]] = set()
        self._engine_conflicts: set[tuple[str, str]] = set()
        self._engine_epochs: dict[str, int] = {}
        self.observation_interval = 10.0
        self._last_observation_at = 0.0
        self._reported_stalls: set[str] = set()
        self._watchdog_actions: set[tuple[str, str]] = set()
        self._message_delivery_window = 300
        self._undelivered_injected: set[int] = set()
        self._receiver_cursors: dict[str, int] = {}
        self._stale_job_seconds = 1800
        self._resource_capacity: dict[str, dict] = {}
        self.phase_metrics: dict[str, dict] = {}
        self._closed_runs: dict[str, str] = {}
        # Runs whose terminal status already gated the instance-stop sweeper;
        # one sweeper.gated event per (run, status) is enough to make a leak
        # visible without flooding the log.
        self._sweeper_gated_runs: set[tuple[str, str]] = set()

    def _phase(self, name: str, operation, *args, **kwargs):
        started = time.monotonic()
        try:
            return operation(*args, **kwargs)
        finally:
            previous = self.phase_metrics.get(name, {})
            duration = round(time.monotonic()-started, 6)
            self.phase_metrics[name] = {"last_seconds": duration, "max_seconds": max(duration, previous.get("max_seconds", 0)),
                                        "calls": previous.get("calls", 0)+1}

    def _start_watcher(self) -> None:
        """Attach the platform watcher once, when the deployment enabled it."""
        if self.watcher is None:
            watch = self.watch_config
            if watch is None or not getattr(watch, "enabled", False):
                return
            from backend.competition.watcher import PlatformWatcher

            self.watcher = PlatformWatcher(
                self,
                interval=getattr(watch, "interval_seconds", 60),
                workflow_ids=getattr(watch, "workflows", ()) or (),
            )
        self.watcher.start()

    def start_worker(self) -> None:
        self._start_watcher()
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._start_loop_thread()
        if self._supervisor is None or not self._supervisor.is_alive():
            self._supervisor = threading.Thread(
                target=self._supervise, name="ipc-competition-sup", daemon=True
            )
            self._supervisor.start()
        if os.name == "posix" and self._pair is None:
            socket_path = self.state.artifact_root / "ipc" / "pair.sock"
            self._pair = PairCoordinator(
                socket_path,
                authorize=self.store.authorize_message,
                execute=self._execute_pair_message,
                claim=self.store.claim_message,
                finish=self.store.finish_message,
            )
            self._pair.start()
        if os.name == "posix" and self._recon is None:
            recon_path = self.state.artifact_root / "ipc" / "recon.sock"
            recon_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            endpoint = f"ipc://{recon_path}"
            if len(endpoint.encode()) <= 100:
                try:
                    self._recon = ReconPublisher(
                        endpoint,
                        self.store.persist_recon_message,
                    )
                    self._recon_endpoint = endpoint
                except Exception:
                    _recovery_logger.debug('Error handled in start_worker', exc_info=True)
                    self._recon = None
                    self._recon_endpoint = None

    def _start_loop_thread(self) -> None:
        """Start the coordinator loop unless one is already running."""
        with self._start_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._thread = threading.Thread(
                target=self._run_loop, name="ipc-competition", daemon=True
            )
            self._thread.start()

    def _supervise(self) -> None:
        """Revive the coordinator if its loop thread ever dies unexpectedly.

        A silent thread death strands every seat until an operator restarts
        the application, so the supervisor stays deliberately independent of
        the loop it watches and never clears ``_stop`` on its own.
        """
        while not self._stop.wait(30):
            if self._thread is not None and self._thread.is_alive():
                continue
            print(
                "[ipc-competition] coordinator thread is not alive; restarting",
                file=sys.stderr,
                flush=True,
            )
            try:
                self._start_loop_thread()
            except Exception as exc:
                _recovery_logger.debug('Error handled in _supervise', exc_info=True)
                print(
                    f"[ipc-competition] supervisor restart failed:"
                    f" {type(exc).__name__}: {exc}",
                    file=sys.stderr,
                    flush=True,
                )

    def shutdown(self) -> None:
        if self.watcher is not None:
            self.watcher.stop()
            self.watcher = None
        self._stop.set()
        self._wake.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=30)
        if self._supervisor and self._supervisor.is_alive():
            self._supervisor.join(timeout=5)
        if self._pair is not None:
            self._pair.close()
            self._pair = None
        if self._recon is not None:
            self._recon.close()
            self._recon = None
            self._recon_endpoint = None
        for project_id, epoch in list(self._engine_epochs.items()):
            with suppress(Exception):
                self.store.release_engine_lease(
                    project_id, "competition", self.engine_owner, epoch=epoch
                )
            self._engine_epochs.pop(project_id, None)
        self._wp_pool.shutdown(wait=True, cancel_futures=True)
        self._digest_pool.shutdown(wait=False, cancel_futures=True)

    @property
    def recon_endpoint(self) -> str | None:
        """ZeroMQ endpoint for asynchronous same-challenge collaboration."""
        return self._recon_endpoint

    def publish_recon(self, message: Envelope) -> dict:
        """Persist then announce one collaboration event.

        All callers use this seam instead of sending directly on a PUB socket.
        On Windows or during a socket restart it intentionally falls back to a
        durable-only write; a later Linux subscriber catches the record up by
        sequence through PostgreSQL.
        """
        if self._recon is not None:
            return self._recon.publish(message)
        return self.store.persist_recon_message(message)

    def _execute_pair_message(self, message, cancel: threading.Event) -> dict:
        handler = getattr(self.state, "competition_message_handler", None)
        if handler is None:
            return {
                "status": "failed",
                "request_id": message.request_id,
                "error": "receiver session has no registered control handler",
            }
        return handler(message, cancel)

    def wake(self) -> None:
        self._wake.set()

    def _run_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except BaseException as exc:
                _recovery_logger.debug('Error handled in _run_loop', exc_info=True)
                try:
                    run = self.store.active_run()
                except Exception:
                    _recovery_logger.debug('Error handled in _run_loop', exc_info=True)
                    run = None
                if run:
                    with suppress(Exception):
                        self.store.schedule_next_sync(
                            run["id"], seconds=self.sync_interval, error=str(exc)
                        )
                        self.store.append_run_event(
                            run["id"], "coordinator.error",
                            {"error": f"{type(exc).__name__}: {exc}"},
                        )
                print(
                    f"[ipc-competition] tick failed: {type(exc).__name__}: {exc}",
                    file=sys.stderr,
                    flush=True,
                )
            self._wake.wait(self.tick_interval)
            self._wake.clear()

    def tick(self) -> None:
        if not self._tick_lock.acquire(blocking=False):
            return
        try:
            if self._process_controls():
                return
            run = self.store.active_run()
            if run is None or not self.store.claim_run_lease(run["id"], self.owner):
                # No live run means no instance can belong to this worker: keep
                # sweeping would retry a stop the platform already answered with
                # 409 forever (795 events, 3h56m after the reference run ended).
                return
            self._retry_pending_instance_stops()
            if run["status"] == "blocked":
                due = _timestamp(run.get("next_sync_at"))
                if due is None or due <= datetime.now(timezone.utc):
                    try:
                        self._platform_for_run(run).preflight()
                        current = self.store.get_run(run["id"])
                        resumed = self.store.transition_run(
                            run["id"], "running", revision=current["revision"]
                        )
                        self.store.append_run_event(
                            run["id"], "run.recovered",
                            {"reason": "startup lease takeover and preflight"},
                        )
                        run = resumed
                    except Exception as exc:
                        _recovery_logger.debug('Error handled in tick', exc_info=True)
                        self.store.schedule_next_sync(run["id"], seconds=self.sync_interval, error=str(exc))
                        self.store.append_run_event(
                            run["id"], "run.recovery_failed", {"error": str(exc)}
                        )
                        return
            if run["status"] in {"running", "paused", "draining"}:
                self.store.heartbeat_run_assignments(run["id"], self.owner)
            self._flush_platform_closed()
            run = self.store.get_run(run["id"])
            if run["status"] in {"finished", "stopped"}:
                return
            if run["status"] in {"running", "paused"}:
                due = _timestamp(run.get("next_sync_at"))
                if due is None or due <= datetime.now(timezone.utc):
                    try:
                        self._refresh_unlocked(run["id"])
                    except Exception as exc:
                        _recovery_logger.debug('Error handled in tick', exc_info=True)
                        self.store.schedule_next_sync(
                            run["id"], seconds=self.sync_interval, error=str(exc)
                        )
                        self.store.append_run_event(
                            run["id"], "run.sync_failed", {"error": str(exc)}
                        )
            if run["status"] not in {"running", "paused", "draining"}:
                return
            self._enforce_deadline(run)
            run = self.store.get_run(run["id"])
            if run["status"] in {"finished", "stopped"}:
                return
            self._expire_at_competition_end(run)
            recovered = self.store.recover_expired_assignments(run["id"], self.owner)
            for assignment in recovered:
                self.store.append_run_event(
                    run["id"], "assignment.recovered",
                    {
                        "assignment_id": assignment["id"],
                        "challenge_id": assignment["challenge_id"],
                        "member": assignment["member"],
                        "epoch": assignment["epoch"],
                    },
                )
            self.store.release_expired_assignments(run["id"])
            self.store.reconcile_inflight_submissions(run["id"])
            self._stop_expired_challenges(run)
            self.store.heartbeat_run_assignments(run["id"], self.owner)
            self._report_stalled_assignments(run)
            self._check_message_delivery(run)
            self._sweep_stale_jobs(run)
            self._renew_project_engines(run)
            if self._process_controls():
                return
            if run["status"] == "running":
                self._process_plan_events(run)
                self._sync_orchestrator_assignments(run)
            self._phase("instance_renewal", self._renew_instances, run)
            self._phase("instance_repair", self._repair_assigned_instances, run)
            self._publish_instance_entries(run)
            if self._process_controls():
                return
            self._phase("submissions", self._process_submissions,
                run,
                allow_new=run["status"] == "running",
            )
            self._advance_run_completion(run)
            current = self.store.get_run(run["id"])
            self._dispatch_wp(current)
            if current["status"] == "running":
                self._schedule_projects(run)
            self._record_observation(current)
        finally:
            self._tick_lock.release()

    deadline_grace_seconds: int = 120

    def _record_observation(self, run: dict) -> None:
        """Sample durable pressure metrics without making them tick-critical."""
        now = time.monotonic()
        if now - self._last_observation_at < self.observation_interval:
            return
        try:
            self.store.observe_run(
                run["id"], self.owner, resource_capacity=self._resource_capacity.get(run["id"]),
            )
            self._last_observation_at = now
        except Exception as exc:
            _recovery_logger.debug('Error handled in _record_observation', exc_info=True)
            self.store.append_run_event(
                run["id"], "observation.failed", {"error": str(exc)}
            )

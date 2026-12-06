from __future__ import annotations

import inspect
from datetime import datetime, timezone
from typing import Any

from backend.competition.local import LocalPlatform
from backend.competition.platform import CompetitionPlatform
from backend.competition.services.support import (
    _recovery_logger,
    _safe_member_config,
    _select_discovered,
    _selected_external_ids,
)
from backend.competition.store import CompetitionConflict
from backend.ops.models import PlatformWorkflowSpec
from backend.ops.service import OpsAgentService


class RunControlMixin:
    """Workflow import, local adoption and revision-controlled run actions.

    Uses the facade-owned state and locks; do not instantiate separately.
    """

    @property
    def ops(self) -> OpsAgentService:
        if self._ops_service is not None:
            return self._ops_service
        service = getattr(self.state, "ops_agent_service", None)
        if service is None:
            service = OpsAgentService(self.state)
            self.state.ops_agent_service = service
        return service

    def _workflow(self, workflow_id: str) -> dict:
        """Load a workflow for preflight or Start without a confirmation gate.

        Start is authorised by the operator pressing Start in the web UI, so this
        path no longer demands a CONFIRM phrase.  The capability token stays
        available for the legacy single-shot execute API, which still verifies it.
        """
        return self.ops.store.get_workflow(workflow_id)

    def _platform_for_workflow(self, workflow: dict) -> CompetitionPlatform:
        if str(getattr(workflow["spec"].challenges, "platform", "")) == "local":
            raise ValueError("local challenges are started through a run, not a workflow")
        if self._platform_factory is not None:
            return self._platform_factory(workflow["id"], workflow["spec"])
        return CompetitionPlatform(self.ops, workflow["id"], workflow["spec"])

    def platform_for_workflow(self, workflow_id: str) -> CompetitionPlatform:
        """Build the live adapter for one workflow without creating a run."""
        return self._platform_for_workflow(self._workflow(workflow_id))

    def _platform_for_run(self, run: dict) -> CompetitionPlatform:
        snapshot = run["config_snapshot"]
        spec = PlatformWorkflowSpec.model_validate(snapshot["workflow_spec"])
        if str(spec.challenges.platform) == "local":
            return self._local_platform(run, snapshot)
        if self._platform_factory is not None:
            return self._platform_factory(run["workflow_id"], spec)
        return CompetitionPlatform(self.ops, run["workflow_id"], spec)

    def _local_project(self, project_id: str) -> dict:
        with self.state.db.connect() as connection:
            row = connection.execute(
                "SELECT id, title, category, status FROM projects WHERE id = %s",
                (project_id,),
            ).fetchone()
        if row is None:
            return {}
        return {
            "project_id": str(row["id"]),
            "title": str(row["title"] or row["id"]),
            "category": str(row["category"] or ""),
            "goal": "",
            "solved": str(row["status"] or "") in {"solved", "completed"},
        }

    def _local_platform(self, run: dict, snapshot: dict) -> LocalPlatform:
        project = snapshot.get("local_project")
        if not isinstance(project, dict) or not project.get("project_id"):
            challenges = self.store.challenges(run["id"])
            project_id = str(challenges[0]["project_id"] or "") if challenges else ""
            project = self._local_project(project_id)
        return LocalPlatform(project, self.state.db)

    def resume_local(self, project_id: str) -> dict | None:
        """Return the one-challenge local run that already owns this Project."""

        existing = self.store.run_by_idempotency(f"local:{project_id}")
        if existing is None:
            return None
        return self.start_local(project_id)

    def start_local(self, project_id: str, idempotency_key: str = "") -> dict:
        """Adopt one existing Project as a single-challenge local run.

        Local CTF has no second execution loop: the Project keeps its id,
        graph, attachments, writeups and history, while the run owns
        scheduling, submission and stop/resume semantics.
        """

        errors = self.state.config.startup_errors()
        if errors:
            raise ValueError("; ".join(errors))
        project = self._local_project(project_id)
        if not project:
            raise KeyError(project_id)
        key = idempotency_key.strip() or f"local:{project_id}"
        existing = self.store.run_by_idempotency(key)
        if existing is not None:
            if existing["status"] in {"stopped", "finished", "paused", "blocked"}:
                self.store.revive_run(existing["id"])
                self.store.append_run_event(
                    existing["id"], "run.resumed", {"mode": "local"}
                )
                self.wake()
                existing = self.store.get_run(existing["id"])
            return self.store.run_snapshot(existing["id"])
        spec = PlatformWorkflowSpec.model_validate(
            {
                "name": f"Local {project['title']}"[:120],
                "challenges": {"platform": "local"},
            }
        )
        workflow = self.ops.store.create_workflow(spec, source="local")
        snapshot = {
            "workflow_spec": spec.model_dump(mode="json"),
            "spec_digest": workflow["spec_digest"],
            "member_config": _safe_member_config(self.state.config.member),
            "member_config_source": "runtime-config",
            "limits_snapshot": {
                "max_concurrent_tasks": self.state.config.limits.max_concurrent_tasks,
                "total_cpu": getattr(self.state.config.limits, "total_cpu", 0),
                "remote_concurrency": 0,
                "remote_source": "local",
            },
            "limits": {},
            "local_project": project,
        }
        run = self.store.create_run(workflow["id"], f"local://{project_id}", key, snapshot)
        if run["status"] != "preflight":
            return self.store.run_snapshot(run["id"])
        self.store.append_run_event(
            run["id"], "run.created", {"workflow_id": workflow["id"], "mode": "local"}
        )
        run = self.store.transition_run(run["id"], "importing", revision=run["revision"])
        challenge = self.store.register_challenge(
            run["id"],
            project_id,
            {
                "title": project["title"],
                "category": project["category"],
                "platform": "local",
                "remote": False,
            },
        )
        self.store.link_project(challenge["id"], project_id)
        self.store.mark_ready(challenge["id"])
        run = self.store.transition_run(run["id"], "running", revision=run["revision"])
        self.store.append_run_event(
            run["id"], "run.started", {"challenge_count": 1, "mode": "local"}
        )
        self.wake()
        return self.store.run_snapshot(run["id"])

    def _import_for_run(
        self, workflow_id: str, spec: PlatformWorkflowSpec,
        external_ids: list[str], run_id: str,
    ) -> dict[str, Any]:
        """Import run-owned Projects while retaining deterministic test seams."""
        importer = self.ops._import
        try:
            accepts_run = "run_id" in inspect.signature(importer).parameters
        except (TypeError, ValueError):
            accepts_run = True
        if accepts_run:
            return importer(workflow_id, spec, external_ids, run_id=run_id)
        return importer(workflow_id, spec, external_ids)

    def preflight(self, workflow_id: str) -> dict:
        errors = self.state.config.startup_errors()
        if errors:
            raise ValueError("; ".join(errors))
        workflow = self._workflow(workflow_id)
        platform = self._platform_for_workflow(workflow)
        challenges = platform.preflight()
        supports_submit = getattr(
            platform,
            "supports_submit",
            workflow["spec"].submit is not None
            or getattr(platform, "client", None) is not None,
        )
        if callable(supports_submit):
            supports_submit = supports_submit()
        supports_instances = getattr(platform, "supports_instances", None)
        if supports_instances is None:
            supports_instances = getattr(platform, "client", None) is not None
        elif callable(supports_instances):
            supports_instances = supports_instances()
        preflight_remote_limit, remote_source = self._resolve_remote_limit(
            workflow["spec"].model_dump(mode="json"), platform,
        )
        return {
            "workflow_id": workflow_id,
            "identity_key": platform.identity,
            "network": platform.network_diagnostics() if callable(getattr(platform, "network_diagnostics", None)) else {},
            "challenge_count": len(challenges),
            "remote_count": sum(bool(item.remote) for item in challenges),
            "ordinary_count": sum(not bool(item.remote) for item in challenges),
            "challenges": [
                {
                    "external_id": str(item.external_id),
                    "title": item.title,
                    "category": item.category,
                    "remote": bool(item.remote),
                    "solved": bool(item.solved),
                }
                for item in challenges
            ],
            "limits": {
                "local_concurrency": self.state.config.limits.max_concurrent_tasks,
                "remote_concurrency": preflight_remote_limit,
                "source": remote_source,
            },
            "capabilities": {
                "submit": bool(supports_submit),
                "instances": bool(supports_instances),
                "async_verdict": bool(
                    workflow["spec"].submit and workflow["spec"].submit.pending_values
                ),
            },
        }

    def start(
        self,
        workflow_id: str,
        idempotency_key: str,
        select: list[str] | None = None,
    ) -> dict:
        errors = self.state.config.startup_errors()
        if errors:
            raise ValueError("; ".join(errors))
        workflow = self._workflow(workflow_id)
        platform = self._platform_for_workflow(workflow)
        supports_submit = getattr(platform, "supports_submit", False)
        if callable(supports_submit):
            supports_submit = supports_submit()
        if not bool(supports_submit):
            raise ValueError("platform adapter does not support flag submission")
        existing = self.store.run_by_idempotency(idempotency_key)
        if existing is not None:
            requested_identity = platform.identity
            stored_identity = str(existing["identity_key"])
            if existing["workflow_id"] != workflow_id or not (
                stored_identity == requested_identity
                or stored_identity.startswith(requested_identity + "/account/")
            ):
                raise CompetitionConflict("idempotency key belongs to another run request")
            return self.store.run_snapshot(existing["id"])
        discovered = _select_discovered(platform.preflight(), select)
        snapshot_limits = {
            "max_concurrent_tasks": self.state.config.limits.max_concurrent_tasks,
            "total_cpu": getattr(self.state.config.limits, "total_cpu", 0),
        }
        snapshot_limits["remote_concurrency"], snapshot_limits["remote_source"] = self._resolve_remote_limit(
            workflow["spec"].model_dump(mode="json"), platform,
        )
        snapshot = {
            "workflow_spec": workflow["spec"].model_dump(mode="json"),
            "spec_digest": workflow["spec_digest"],
            "member_config": _safe_member_config(self.state.config.member),
            "member_config_source": "runtime-config",
            "limits_snapshot": snapshot_limits,
            "limits": {},
        }
        if select is not None:
            snapshot["selected_external_ids"] = [
                str(item.external_id) for item in discovered
            ]
        run = self.store.create_run(
            workflow_id, platform.identity, idempotency_key, snapshot
        )
        if run["status"] != "preflight":
            return self.store.run_snapshot(run["id"])
        self.store.append_run_event(run["id"], "run.created", {"workflow_id": workflow_id})
        run = self.store.transition_run(run["id"], "importing", revision=run["revision"])
        try:
            imported = self._import_for_run(
                workflow_id,
                workflow["spec"],
                [item.external_id for item in discovered],
                run["id"],
            )["imported"]
            projects = {item["external_id"]: item["project_id"] for item in imported}
            for item in discovered:
                challenge = self.store.register_challenge(
                    run["id"], item.external_id, self._challenge_metadata(item)
                )
                self.store.link_project(challenge["id"], projects[item.external_id])
                if item.solved:
                    self.store.mark_external_solved(challenge["id"])
                    self._release_external_solved(run, challenge)
                    self.store.append_run_event(
                        run["id"], "challenge.external_solved",
                        {"challenge_id": challenge["id"], "external_id": item.external_id},
                    )
                else:
                    self.store.mark_ready(challenge["id"])
            run = self.store.transition_run(
                run["id"], "running", revision=run["revision"]
            )
            self.store.append_run_event(
                run["id"], "run.started", {"challenge_count": len(discovered)}
            )
            self._validate_run_window(run, platform)
            self.wake()
            return self.store.run_snapshot(run["id"])
        except Exception as exc:
            current = self.store.get_run(run["id"])
            if current["status"] == "importing":
                self.store.transition_run(
                    run["id"], "blocked", revision=current["revision"]
                )
            self.store.schedule_next_sync(run["id"], seconds=self.sync_interval, error=str(exc))
            self.store.append_run_event(
                run["id"], "run.blocked", {"reason": type(exc).__name__}
            )
            raise

    @staticmethod
    def _challenge_metadata(item) -> dict[str, Any]:
        platform_data = getattr(item, "platform_data", None) or {}
        solve_count = platform_data.get("solve_count")
        try:
            solve_count = int(solve_count) if solve_count is not None else None
        except (TypeError, ValueError):
            solve_count = None
        metadata: dict[str, Any] = {
            "title": item.title,
            "category": item.category,
            "description": item.description,
            "attachment_count": len(item.attachment_urls),
            "remote": bool(item.remote),
            "external_solved": bool(item.solved),
            "hints": list(item.hints),
            "synced_at": datetime.now(timezone.utc).isoformat(),
        }
        if solve_count is not None:
            metadata["solve_count"] = solve_count
        difficulty = str(platform_data.get("difficulty") or "").strip().lower()
        if difficulty:
            metadata["difficulty"] = difficulty
        container_type = platform_data.get("container_type")
        if container_type:
            metadata["container_type"] = str(container_type)
        try:
            score = float(platform_data.get("score"))
        except (TypeError, ValueError):
            score = None
        if score is not None and 0 <= score < float("inf"):
            metadata["score"] = score
        return metadata

    def control(self, run_id: str, action: str, revision: int, operation_id: str | None = None, **steering) -> dict:
        if action == "steer":
            if operation_id:
                raise ValueError("steer does not accept operation_id")
            return self.steer(run_id, revision=revision, **steering)
        if not self._tick_lock.acquire(blocking=False):
            if not callable(getattr(self.store, "queue_control", None)):
                error = CompetitionConflict("another competition operation is in progress; retry after 20 seconds")
                error.retry_after = 20
                raise error
            operation = self.store.queue_control(run_id, action, revision, operation_id)
            self.wake()
            return {**self.store.run_snapshot(run_id), "control_operation": operation}
        try:
            if operation_id:
                operation = self.store.queue_control(run_id, action, revision, operation_id)
                self.wake()
                return {**self.store.run_snapshot(run_id), "control_operation": operation}
            return self._control_unlocked(run_id, action, revision)
        finally:
            self._tick_lock.release()

    def _control_unlocked(self, run_id: str, action: str, revision: int) -> dict:
        run = self.store.get_run(run_id)
        if run["revision"] != revision:
            raise CompetitionConflict("stale run revision")
        if action == "reset_exhausted":
            self.store.reset_challenge_exhausted(run_id, revision=revision)
            self.wake()
            return self.store.run_snapshot(run_id)
        if action == "refresh":
            self._refresh_unlocked(run_id)
            return self.store.run_snapshot(run_id)
        target = {"pause": "paused", "resume": "running", "stop": "stopped"}.get(action)
        if target is None:
            raise ValueError("unsupported run action")
        if run["status"] != target:
            self.store.transition_run(run_id, target, revision=revision, permit_active=action == "stop")
        if action == "stop":
            self._teardown_stopped_run(run_id, run)
        elif action == "pause":
            self._stop_run_projects(run_id)
            self.store.release_run_assignments(run_id)
        self.store.append_run_event(run_id, f"run.{target}", {})
        if action == "resume":
            self.wake()
        return self.store.run_snapshot(run_id)

    def _process_controls(self) -> bool:
        if not callable(getattr(self.store, "claim_control", None)):
            return False
        processed = False
        for _ in range(10):
            operation = self.store.claim_control(self.owner)
            if operation is None:
                break
            error = None
            try:
                run = self.store.get_run(operation["run_id"])
                self._control_unlocked(run["id"], operation["action"], run["revision"])
            except Exception as exc:
                _recovery_logger.debug("Control operation failed", exc_info=True)
                error = f"{type(exc).__name__}: {exc}"[:2000]
            if self.store.finish_control(operation, error=error):
                self.store.append_run_event(operation["run_id"], "run.control_failed" if error else "run.control_completed",
                                            {"operation_id": operation["id"], "action": operation["action"], "error": error})
            processed = True
        return processed

    def update_limits(self, run_id: str, limits: dict, revision: int) -> dict:
        if not self._tick_lock.acquire(timeout=20):
            error = CompetitionConflict("another competition operation is in progress; retry after 20 seconds")
            error.retry_after = 20
            raise error
        try:
            updated = self.store.update_limits(run_id, limits, revision=revision)
            self.store.append_run_event(run_id, "run.limits_updated", {"limits": limits})
            self.wake()
            return self.store.run_snapshot(updated["id"])
        finally:
            self._tick_lock.release()

    def refresh(self, run_id: str) -> dict:
        if not self._tick_lock.acquire(blocking=False):
            raise CompetitionConflict("another competition operation is in progress")
        try:
            return self._refresh_unlocked(run_id)
        finally:
            self._tick_lock.release()

    def _refresh_unlocked(self, run_id: str) -> dict:
        run = self.store.get_run(run_id)
        platform = self._platform_for_run(run)
        try:
            discovered = platform.challenges()
        except Exception as exc:
            if self._is_platform_closed(exc):
                self._note_platform_closed(run_id, exc)
            raise
        selected = _selected_external_ids(run)
        if selected is not None:
            discovered = [
                item for item in discovered if item.external_id in selected
            ]
        known = {item["external_id"]: item for item in self.store.challenges(run_id)}
        new_items = [item for item in discovered if item.external_id not in known]
        projects: dict[str, str] = {}
        if new_items:
            imported = self._import_for_run(
                run["workflow_id"], platform.spec,
                [item.external_id for item in new_items],
                run["id"],
            )["imported"]
            projects = {item["external_id"]: item["project_id"] for item in imported}
        for item in discovered:
            challenge = self.store.register_challenge(
                run_id, item.external_id, self._challenge_metadata(item)
            )
            if item.external_id in projects:
                self.store.link_project(challenge["id"], projects[item.external_id])
            if item.solved:
                self.store.mark_external_solved(challenge["id"])
                self._release_external_solved(run, challenge)
            elif item.external_id in projects:
                self.store.mark_ready(challenge["id"])
        discovered_ids = {item.external_id for item in discovered}
        for external_id, challenge in known.items():
            if external_id not in discovered_ids and challenge["state"] not in {
                "solved", "expired", "cancelled", "exhausted"
            }:
                self.store.set_challenge_state(challenge["id"], "withdrawn")
        self.store.schedule_next_sync(run_id, seconds=self.sync_interval)
        self.store.append_run_event(
            run_id, "run.synchronized",
            {"challenge_count": len(discovered), "new_count": len(new_items)},
        )
        return {"challenge_count": len(discovered), "new_count": len(new_items)}

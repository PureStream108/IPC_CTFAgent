from __future__ import annotations

from psycopg.errors import UndefinedColumn, UndefinedTable

from backend.blackboard import edge_store, graph_store
from backend.core.engine_lease import claim_engine_lease, release_engine_lease
from backend.core.orchestration.support import (
    _recovery_logger,
)


class OrchestrationLeasesMixin:
    """Project engine leases and fenced intent heartbeats.

    Uses the facade-owned state and locks; do not instantiate separately.
    """

    def _engine_context(self, project_id: str) -> tuple[str, str] | None:
        """Select the scheduler identity that may own a Project.

        Competition projects are executed by the legacy Member runtime for
        compatibility, but the competition coordinator remains the scheduler
        owner.  Reusing its owner token lets both components renew one fence
        without allowing a standalone legacy start to steal it.
        """
        if self._competition_project(project_id):
            owner = getattr(self.state, "competition_engine_owner", None)
            if not owner:
                return None
            return "competition", str(owner)
        return "legacy", self._engine_owner

    def _claim_project_engine_lease(self, project_id: str) -> bool:
        context = self._engine_context(project_id)
        if context is None:
            return False
        kind, owner = context
        try:
            lease = claim_engine_lease(
                self.state.db, project_id, kind, owner,
                seconds=max(30, self.state.config.runtime.interval * 6),
            )
        except (UndefinedColumn, UndefinedTable):
            return True
        if lease is None:
            self._throttled_log(
                "engine_lease_conflict", project_id, project_id,
                requested_kind=kind, requested_owner=owner,
            )
            return False
        with self._lock:
            if not hasattr(self, "_engine_leases"):
                self._engine_leases = {}
            self._engine_leases[project_id] = (
                kind, owner, int(lease["engine_epoch"])
            )
        return True

    def _release_project_engine_lease(self, project_id: str) -> None:
        with self._lock:
            context = getattr(self, "_engine_leases", {}).pop(project_id, None)
        if context is None:
            return
        try:
            release_engine_lease(
                self.state.db, project_id, context[0], context[1], epoch=context[2]
            )
        except Exception:
            _recovery_logger.debug('Error handled in _release_project_engine_lease', exc_info=True)
            return

    def _ensure_project_lease(self, project_id: str) -> bool:
        if not self._claim_project_engine_lease(project_id):
            with self._lock:
                had_project_lease = project_id in self._project_leases
            if had_project_lease:
                self._release_project_lease(project_id)
            return False
        with self._lock:
            token = self._project_leases.get(project_id)
        with self.state.db.connect() as connection:
            renewed = graph_store.claim_project_lease(
                connection,
                project_id,
                self.state.instance_id,
                token=token,
                timeout=max(60, self.state.config.runtime.interval * 6),
            )
        if renewed is None:
            with self._lock:
                self._project_leases.pop(project_id, None)
            self._release_project_engine_lease(project_id)
            return False
        with self._lock:
            self._project_leases[project_id] = renewed
        return True

    def _heartbeat_project_leases(self) -> None:
        with self._lock:
            project_ids = list(self._project_leases)
        for project_id in project_ids:
            status = self.lifecycle.status(project_id)
            if status not in ("created", "running", "flag_found"):
                self._release_project_lease(project_id)
                continue
            if not self._ensure_project_lease(project_id):
                self._fence_project_after_lease_loss(project_id)
                self.state.logger.project(
                    "project_lease_lost", project_id, instance=self.state.instance_id
                )

    def _release_project_lease(self, project_id: str) -> None:
        with self._lock:
            token = self._project_leases.pop(project_id, None)
        if token is None:
            self._release_project_engine_lease(project_id)
            return
        with self.state.db.connect() as connection:
            graph_store.release_project_lease(
                connection, project_id, self.state.instance_id, token
            )
        self._release_project_engine_lease(project_id)

    def _fence_project_after_lease_loss(self, project_id: str) -> None:
        self._remove_queued_project(project_id)
        with self._lock:
            members = list(self._members.get(project_id, {}).values())
        for member in members:
            member.stop()
        self._release_owned_intent_leases(project_id)
        self.resources.release_project(project_id)
        self.projects.teardown(project_id)

    def _release_owned_intent_leases(self, project_id: str) -> None:
        with self._lock:
            for key in [key for key in self._intent_leases if key[0] == project_id]:
                self._intent_leases.pop(key, None)
        owner_prefix = f"{self.state.instance_id}:"
        with self.state.db.connect() as connection:
            connection.execute(
                "UPDATE intents SET worker = NULL, lease_owner = NULL, lease_token = NULL, "
                "lease_expires_at = NULL, last_heartbeat_at = NULL "
                "WHERE project_id = %s AND concluded_at IS NULL "
                "AND left(lease_owner, length(%s)) = %s",
                (project_id, owner_prefix, owner_prefix),
            )

    def _heartbeat_intent_leases(self) -> None:
        with self._lock:
            leases = list(self._intent_leases.items())
            owned_projects = set(self._project_leases)
        for (project_id, intent_id), lease in leases:
            with self._lock:
                future = self._task_index.get((project_id, intent_id))
            if future is not None and future.done():
                self._release_member_assignment(
                    project_id,
                    intent_id,
                    lease.owner,
                    lease.token,
                )
                continue
            if project_id not in owned_projects:
                self._release_member_assignment(
                    project_id,
                    intent_id,
                    lease.owner,
                    lease.token,
                )
                with self._lock:
                    member = self._members.get(project_id, {}).get(lease.worker)
                if member is not None:
                    member.stop()
                continue
            with self.state.db.connect() as connection:
                renewed = edge_store.claim_intent(
                    connection,
                    project_id,
                    intent_id,
                    lease.worker,
                    lease_owner=lease.owner,
                    lease_token=lease.token,
                    timeout=self.state.config.runtime.intent_timeout,
                )
                row = (
                    edge_store.get_intent(connection, project_id, intent_id)
                    if renewed is None
                    else None
                )
            if renewed is not None:
                continue
            with self._lock:
                current = self._intent_leases.get((project_id, intent_id))
                if current is not None and current.token == lease.token:
                    self._intent_leases.pop((project_id, intent_id), None)
                member = self._members.get(project_id, {}).get(lease.worker)
            if row is None or row["concluded_at"] is not None or row["lease_owner"] is None:
                continue
            if member is not None:
                member.stop()
            self.state.logger.project(
                "intent_lease_lost",
                project_id,
                intent=intent_id,
                member=lease.worker,
            )

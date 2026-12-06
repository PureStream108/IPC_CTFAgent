from __future__ import annotations

from backend.blackboard import graph_store

TRANSITIONS = {
    "created": {"running", "stopped", "parked"},
    # "parked" is the terminal state a reclaimed project is parked into
    # projects.status. The scheduler owns re-dispatch and explicitly moves it
    # back to "running"; stopping a parked project is always legal.
    "running": {
        "completed", "flag_found", "stopped", "timeout", "infra_error",
        "failed", "parked",
    },
    "flag_found": {"solved", "running", "failed"},
    "solved": set(),
    "completed": set(),
    "timeout": {"running"},
    "infra_error": {"running", "stopped"},
    "failed": {"running", "stopped"},
    "stopped": {"running"},
    "parked": {"running", "stopped"},
}


class LifecycleError(RuntimeError):
    pass


class Lifecycle:
    def __init__(self, db):
        self.db = db

    def status(self, project_id: str) -> str | None:
        with self.db.connect() as conn:
            row = graph_store.get_project_row(conn, project_id)
            return row["status"] if row else None

    def transition(self, project_id: str, target: str) -> str:
        with self.db.connect() as conn:
            row = graph_store.get_project_row(conn, project_id)
            if row is None:
                raise LifecycleError(f"no project {project_id}")
            current = row["status"]
            if current == target:
                return target
            if target not in TRANSITIONS.get(current, set()):
                raise LifecycleError(f"illegal transition {current} -> {target}")
            graph_store.set_status(conn, project_id, target)
        return target

from __future__ import annotations

from backend.competition.repositories.assignments import AssignmentRepositoryMixin
from backend.competition.repositories.messages import MessageRepositoryMixin
from backend.competition.repositories.plans import PlanRepositoryMixin
from backend.competition.repositories.runs import RunRepositoryMixin
from backend.competition.repositories.sessions import SessionRepositoryMixin
from backend.competition.repositories.submissions import SubmissionRepositoryMixin
from backend.competition.repositories.support import (
    _SECRET_KEYS as _SECRET_KEYS,
    SERVICE_MEMBER_ID as SERVICE_MEMBER_ID,
    WRITER_LEASE_SECONDS as WRITER_LEASE_SECONDS,
    CompetitionConflict as CompetitionConflict,
    _redact_snapshot as _redact_snapshot,
    new_id as new_id,
)
from backend.competition.repositories.views import RunViewsMixin
from backend.competition.repositories.writeups import WriteupRepositoryMixin


class CompetitionStore(
    PlanRepositoryMixin,
    RunRepositoryMixin,
    AssignmentRepositoryMixin,
    SessionRepositoryMixin,
    SubmissionRepositoryMixin,
    RunViewsMixin,
    MessageRepositoryMixin,
    WriteupRepositoryMixin,
):
    """Short transactions only: callers perform network/model work outside.

    Slot and identity transitions are serialized per run with an advisory
    lock. Sharding by run means two concurrent competitions never contend, and
    within a run only the transitions that actually race take the lock. It is
    deliberately not held during model calls, downloads, or platform requests.
    """

    provider_progress_events = True

    def __init__(self, db):
        self.db = db

    def claim_engine_lease(
        self, project_id: str, kind: str, owner: str, *, seconds: int = 60
    ) -> dict | None:
        """Claim the project-level legacy/competition scheduler fence."""
        from backend.core.engine_lease import claim_engine_lease

        return claim_engine_lease(
            self.db, project_id, kind, owner, seconds=seconds
        )

    def renew_engine_lease(
        self, project_id: str, kind: str, owner: str, *, epoch: int,
        seconds: int = 60
    ) -> bool:
        from backend.core.engine_lease import renew_engine_lease

        return renew_engine_lease(
            self.db, project_id, kind, owner, epoch=epoch, seconds=seconds
        )

    def release_engine_lease(
        self, project_id: str, kind: str, owner: str, *, epoch: int
    ) -> bool:
        from backend.core.engine_lease import release_engine_lease

        return release_engine_lease(self.db, project_id, kind, owner, epoch=epoch)

    def release_engine_leases_for_owner(
        self, kind: str, owner: str, *, epochs: dict[str, int]
    ) -> int:
        from backend.core.engine_lease import release_engine_leases_for_owner

        return release_engine_leases_for_owner(self.db, kind, owner, epochs=epochs)

    def engine_lease(self, project_id: str) -> dict | None:
        from backend.core.engine_lease import engine_lease

        return engine_lease(self.db, project_id)

    @staticmethod
    def _lock(connection, run_id: str | None) -> None:
        """Serialize racing transitions of one run.

        Sharding by run keeps an unrelated run's slot transition from waiting
        behind this one.  ``run_id`` is None only for the cross-run invariant
        in ``create_run`` ("at most one active competition"), which cannot be
        expressed inside a single run's scope.
        """
        if run_id is None:
            connection.execute("SELECT pg_advisory_xact_lock(71342691)")
            return
        connection.execute(
            "SELECT pg_advisory_xact_lock(hashtext(%s))",
            (f"competition-run:{run_id}",),
        )

    @staticmethod
    def _run_of_assignment(connection, assignment_id: str) -> str | None:
        row = connection.execute(
            "SELECT run_id FROM competition_assignments WHERE id=%s",
            (assignment_id,),
        ).fetchone()
        return row["run_id"] if row else None

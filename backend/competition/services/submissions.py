from __future__ import annotations

from contextlib import suppress

from backend.blackboard import edge_store, node_store
from backend.competition.services.support import (
    _recovery_logger,
)
from backend.competition.store import SERVICE_MEMBER_ID, CompetitionConflict
from backend.core.flag_stats import account_for_project
from backend.core.ipc import accept_verified_flag


class CompetitionSubmissionsMixin:
    """Candidate submission, platform reconciliation and verified closeout.

    Uses the facade-owned state and locks; do not instantiate separately.
    """

    def submit_candidate(
        self, run_id: str, challenge_id: str, session_id: str,
        flag: str, evidence: str, generation: int,
    ) -> dict:
        assignment = next(
            (
                item for item in self.store.assignments(run_id, active_only=True)
                if item["challenge_id"] == challenge_id
                and item["session_id"] == session_id
                and item["role"] != "wp"
            ),
            None,
        )
        if assignment is None:
            raise CompetitionConflict("session has no active assignment for this challenge")
        queued = self.store.queue_candidate(
            assignment, flag, evidence, generation
        )
        self.store.append_run_event(
            run_id, "submission.queued",
            {"challenge_id": challenge_id, "submission_id": queued["id"]},
        )
        self.wake()
        return queued

    def _process_submissions(self, run: dict, *, allow_new: bool = True) -> None:
        platform = self._platform_for_run(run)
        self._ingest_project_candidates(run)
        with self.state.db.connect() as connection:
            closeout_rows = connection.execute(
                """SELECT s.*,c.external_id,c.project_id FROM competition_submissions s
                   JOIN competition_challenges c ON c.id=s.challenge_id
                   LEFT JOIN projects p ON p.id=c.project_id
                   WHERE s.run_id=%s AND s.status='correct' AND p.id IS NOT NULL
                     AND COALESCE((s.verdict->>'challenge_complete')::boolean, true)
                     AND (p.status IS DISTINCT FROM 'solved'
                          OR EXISTS (SELECT 1 FROM competition_assignments a
                                     WHERE a.challenge_id=c.id AND a.released_at IS NULL))
                   ORDER BY s.created_at""",
                (run["id"],),
            ).fetchall()
        for submission in closeout_rows:
            challenge = next(
                item for item in self.store.challenges(run["id"])
                if item["id"] == submission["challenge_id"]
            )
            self._on_correct(run, challenge, submission["candidate"])
        with self.state.db.connect() as connection:
            unresolved = connection.execute(
                """SELECT s.*,c.external_id FROM competition_submissions s
                   JOIN competition_challenges c ON c.id=s.challenge_id
                   WHERE s.run_id=%s AND s.status IN ('pending','unknown')
                   AND s.platform_submission_id IS NOT NULL ORDER BY s.created_at""",
                (run["id"],),
            ).fetchall()
        for submission in unresolved:
            try:
                result = platform.query(
                    submission["external_id"], submission["platform_submission_id"]
                )
            except Exception:
                _recovery_logger.debug('Error handled in _process_submissions', exc_info=True)
                continue
            finished = self.store.finish_submission(submission["id"], result)
            self.store.append_run_event(
                run["id"], "submission.verdict",
                {"challenge_id": submission["challenge_id"], "submission_id": submission["id"],
                 "verdict": finished["status"], "source": "query"},
            )
            if finished["status"] == "correct" and (finished.get("verdict") or {}).get("challenge_complete", True):
                challenge = next(
                    item for item in self.store.challenges(run["id"])
                    if item["id"] == submission["challenge_id"]
                )
                self._on_correct(run, challenge, submission["candidate"])
        if not allow_new:
            return
        while not self._stop.is_set():
            submission = self.store.claim_submission(run["id"])
            if submission is None:
                break
            challenge = next(
                item for item in self.store.challenges(run["id"])
                if item["id"] == submission["challenge_id"]
            )
            try:
                result = platform.submit(challenge["external_id"], submission["candidate"])
            except Exception:
                _recovery_logger.debug('Error handled in _process_submissions', exc_info=True)
                result = {"verdict": "unknown"}
            finished = self.store.finish_submission(submission["id"], result)
            self.store.append_run_event(
                run["id"], "submission.verdict",
                {"challenge_id": challenge["id"], "submission_id": submission["id"],
                 "verdict": finished["status"]},
            )
            if finished["status"] == "correct" and (finished.get("verdict") or {}).get("challenge_complete", True):
                self._on_correct(run, challenge, submission["candidate"])
                self._mark_project_candidate(
                    challenge, submission["candidate"], "verified"
                )
            elif finished["status"] == "correct":
                self._mark_project_candidate(challenge, submission["candidate"], "verified")
                self.store.append_run_event(run["id"], "challenge.flag_progress",
                                            {"challenge_id": challenge["id"], "progress": finished.get("verdict")})
                orchestrator = self.state.orchestrator
                if challenge.get("project_id") and orchestrator is not None:
                    with suppress(Exception):
                        orchestrator._resume_after_verdict(challenge["project_id"], reason="flag accepted; remaining platform objectives are incomplete")
            elif finished["status"] in {"wrong", "rejected"}:
                self._mark_project_candidate(
                    challenge, submission["candidate"], "rejected"
                )
                orchestrator = self.state.orchestrator
                if challenge.get("project_id") and orchestrator is not None:
                    with suppress(Exception):
                        orchestrator._resume_after_verdict(
                            challenge["project_id"], reason="platform rejected candidate"
                        )
            elif finished["status"] in {"unknown", "auth_required"}:
                self._mark_project_candidate(
                    challenge, submission["candidate"], "unknown"
                )
            if finished["status"] in {"pending", "unknown", "auth_required"}:
                break

    def _ingest_project_candidates(self, run: dict) -> None:
        with self.state.db.connect() as connection:
            rows = connection.execute(
                """SELECT f.id,f.normalized_flag,f.evidence_artifact,c.id AS challenge_id
                   FROM flag_submissions f
                   JOIN competition_challenges c ON c.project_id=f.project_id
                   JOIN competition_run_challenges rc ON rc.challenge_id=c.id
                   WHERE rc.run_id=%s AND f.status='pending'
                   ORDER BY f.id""",
                (run["id"],),
            ).fetchall()
        for row in rows:
            try:
                self.store.queue_recovered_candidate(
                    run["id"], row["challenge_id"], row["normalized_flag"],
                    row.get("evidence_artifact") or "candidate produced by the assigned Member session",
                )
            except CompetitionConflict:
                continue

    def _mark_project_candidate(self, challenge: dict, flag: str, status: str) -> None:
        project_id = challenge.get("project_id")
        if not project_id:
            return
        account = None
        with self.state.db.connect() as connection:
            connection.execute(
                """UPDATE flag_submissions SET status=%s,
                   verified_at=CASE WHEN %s='verified' THEN now() ELSE verified_at END
                   WHERE project_id=%s AND normalized_flag=%s
                   AND status IN ('pending','judging','unknown','error')""",
                (status, status, project_id, flag.strip()),
            )
            if status == "rejected":
                account = account_for_project(connection, project_id)
            if account is not None and account.disproves_claim():
                self.state.logger.project(
                    "flag_claim_disproved",
                    project_id,
                    verified=account.verified,
                    rejected=account.rejected,
                    rejected_values=list(account.rejected_values),
                )

    def _on_correct(self, run: dict, challenge: dict, flag: str) -> None:
        with self.state.db.connect() as connection:
            partial = connection.execute(
                """SELECT verdict FROM competition_submissions WHERE run_id=%s AND challenge_id=%s
                   AND candidate=%s AND status='correct' ORDER BY created_at DESC LIMIT 1""",
                (run["id"], challenge["id"], flag),
            ).fetchone()
        if partial and (partial.get("verdict") or {}).get("challenge_complete") is False:
            return
        project_id = challenge.get("project_id")
        orchestrator = self.state.orchestrator
        if project_id:
            try:
                with self.state.db.connect() as connection:
                    self.store._lock(connection, run["id"])
                    connection.execute("SELECT id FROM projects WHERE id=%s FOR UPDATE", (project_id,))
                    goal = connection.execute(
                        "SELECT 1 FROM intents WHERE project_id=%s AND to_fact_id='goal' LIMIT 1",
                        (project_id,),
                    ).fetchone()
                    if goal is None:
                        fact = node_store.reserve_fact(
                            connection, project_id,
                            "Verified flag submitted through the competition closeout API.",
                        )
                        node_store.insert_fact(connection, project_id, fact.id, fact.description)
                        edge_store.complete_goal_intent(
                            connection, project_id, [fact.id],
                            "verified flag submission", SERVICE_MEMBER_ID,
                        )
                    accept_verified_flag(
                        connection, project_id, flag,
                        source=f"competition:{run['workflow_id']}",
                    )
                    from backend.core.postprocess_store import (
                        enqueue_postprocess,
                    )

                    enqueue_postprocess(connection, project_id)
                    self.store.finalize_correct_challenge(connection, run["id"], challenge["id"])
            except Exception as exc:
                _recovery_logger.debug('Error handled in _on_correct', exc_info=True)
                self.store.append_run_event(
                    run["id"], "challenge.closeout_failed",
                    {"challenge_id": challenge["id"], "error": str(exc)},
                )
                with suppress(Exception):
                    current = self.store.get_run(run["id"])
                    if current["status"] == "running":
                        self.store.transition_run(
                            run["id"], "blocked", revision=current["revision"]
                        )
                return
            if orchestrator is not None:
                with suppress(Exception):
                    orchestrator.stop_project(project_id)
            self._release_project_engine(project_id)
        for assignment in self.store.assignments(run["id"], active_only=True):
            if assignment["challenge_id"] == challenge["id"] and assignment["role"] != "wp":
                self.store.release(
                    assignment["id"], assignment["lease_owner"], assignment["epoch"]
                )
        if self._instance_ready(challenge["id"]):
            self._submit_stop(run, challenge)
        self._prestart_lookahead(run)

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone

from psycopg.types.json import Jsonb

from backend.competition.repositories.support import CompetitionConflict, new_id


class PlanRepositoryMixin:
    """Short, serialized ledger transactions and durable task notifications."""

    @contextmanager
    def plan_transaction(self, run_id, connection=None):
        if connection is not None:
            yield connection
        else:
            with self.db.connect() as conn:
                self._lock(conn, run_id)
                yield conn

    @staticmethod
    def _plan_event(conn, run_id, kind, payload):
        return conn.execute(
            "INSERT INTO competition_run_events(run_id,kind,payload) VALUES (%s,%s,%s) RETURNING *",
            (run_id, kind, Jsonb(payload)),
        ).fetchone()

    def progress_signature(self, challenge, *, connection=None):
        with self.plan_transaction(challenge["run_id"], connection) as conn:
            pid = challenge.get("project_id")
            row = conn.execute(
                """SELECT (SELECT count(*) FROM facts WHERE project_id=%s) AS facts,
                   (SELECT count(*) FROM intents WHERE project_id=%s AND to_fact_id IS NOT NULL) AS intents,
                   (SELECT flag IS NOT NULL AND flag<>'' FROM projects WHERE id=%s) AS flag""",
                (pid, pid, pid),
            ).fetchone()
            return {
                "facts": int(row["facts"]),
                "intents": int(row["intents"]),
                "flags": int(bool(row["flag"])),
            }

    def recent_plans(self, challenge_id, *, limit=8, connection=None):
        if connection is None:
            with self.db.connect() as conn:
                return self.recent_plans(challenge_id, limit=limit, connection=conn)
        return connection.execute(
            "SELECT * FROM competition_plans WHERE challenge_id=%s ORDER BY seq DESC LIMIT %s",
            (challenge_id, max(1, min(limit, 100))),
        ).fetchall()

    def active_plans(self, challenge_id, *, connection=None):
        if connection is None:
            with self.db.connect() as conn:
                return self.active_plans(challenge_id, connection=conn)
        return connection.execute(
            "SELECT * FROM competition_plans WHERE challenge_id=%s AND retired_at IS NULL ORDER BY seq",
            (challenge_id,),
        ).fetchall()

    def append_plan(
        self,
        run_id,
        challenge_id,
        *,
        source,
        member=None,
        diagnosis="",
        directions=(),
        must_intents=(),
        ban_repeats=(),
        evidence=None,
        connection=None,
    ):
        if source not in {"member", "policy", "human"}:
            raise ValueError("invalid plan source")
        with self.plan_transaction(run_id, connection) as conn:
            challenge = conn.execute(
                "SELECT * FROM competition_challenges WHERE id=%s AND run_id=%s FOR UPDATE",
                (challenge_id, run_id),
            ).fetchone()
            if challenge is None:
                raise CompetitionConflict("challenge is outside the run")
            active = self.active_plans(challenge_id, connection=conn)
            # An ignored binding must be retried before a member/policy can replace it.
            blocked = next(
                (
                    p
                    for p in active
                    if p["outcome"] == "ignored" and p["member"] in (None, member)
                ),
                None,
            )
            if blocked and source != "human":
                return blocked
            prior = [
                p
                for p in active
                if p["member"] == member and p["outcome"] in {"executed", "empty"}
            ]
            for p in prior:
                conn.execute(
                    "UPDATE competition_plans SET retired_at=now(),updated_at=now() WHERE id=%s",
                    (p["id"],),
                )
            # The run advisory lock serializes MAX+1, including concurrent report writers.
            seq = conn.execute(
                "SELECT COALESCE(MAX(seq),0)+1 AS seq FROM competition_plans WHERE challenge_id=%s",
                (challenge_id,),
            ).fetchone()["seq"]
            proof = dict(evidence or {})
            proof.setdefault(
                "progress_sig", self.progress_signature(challenge, connection=conn)
            )
            plan = conn.execute(
                """INSERT INTO competition_plans
                   (id,run_id,challenge_id,seq,source,member,diagnosis,directions,must_intents,ban_repeats,evidence)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *""",
                (
                    new_id(),
                    run_id,
                    challenge_id,
                    seq,
                    source,
                    member,
                    diagnosis,
                    Jsonb(list(directions)[:4]),
                    Jsonb(list(must_intents)),
                    Jsonb(list(ban_repeats)),
                    Jsonb(proof),
                ),
            ).fetchone()
            conn.execute(
                "UPDATE competition_challenges SET metadata=metadata || %s WHERE id=%s",
                (Jsonb({"plan_seq": seq}), challenge_id),
            )
            self._plan_event(
                conn,
                run_id,
                "plan.created",
                {
                    "challenge_id": challenge_id,
                    "plan_id": plan["id"],
                    "seq": seq,
                    "source": source,
                },
            )
            return plan

    def settle_plan(
        self, plan, outcome, *, evidence, refresh_misses=3, connection=None
    ):
        with self.plan_transaction(plan["run_id"], connection) as conn:
            current = conn.execute(
                "SELECT * FROM competition_plans WHERE id=%s FOR UPDATE", (plan["id"],)
            ).fetchone()
            if not current or current["retired_at"]:
                return current
            misses = (
                0
                if outcome == "oracle"
                else current["misses"] + int(outcome == "ignored")
            )
            retire = outcome == "oracle" or (
                outcome == "ignored" and misses >= refresh_misses
            )
            updated = conn.execute(
                """UPDATE competition_plans SET outcome=%s,misses=%s,evidence=evidence || %s,
                   retired_at=CASE WHEN %s THEN now() ELSE NULL END,updated_at=now() WHERE id=%s RETURNING *""",
                (outcome, misses, Jsonb(evidence), retire, plan["id"]),
            ).fetchone()
            payload = {
                "challenge_id": plan["challenge_id"],
                "plan_id": plan["id"],
                "outcome": outcome,
                "misses": misses,
            }
            self._plan_event(conn, plan["run_id"], "plan.settled", payload)
            if outcome == "ignored":
                self._plan_event(
                    conn,
                    plan["run_id"],
                    "challenge.binding_retired"
                    if retire
                    else "challenge.binding_tightened",
                    payload,
                )
            elif outcome == "empty":
                self._plan_event(
                    conn,
                    plan["run_id"],
                    "challenge.plan_empty",
                    {**payload, "watchdog": True},
                )
            return updated

    def record_member_report(self, assignment, report, *, task_id):
        with self.plan_transaction(assignment["run_id"]) as conn:
            self._check_plan_writer(conn, assignment)
            if assignment["role"] != "primary":
                return None
            previous = conn.execute(
                "SELECT id FROM competition_plans WHERE challenge_id=%s AND evidence->>'report_id'=%s",
                (assignment["challenge_id"], report.id),
            ).fetchone()
            if previous:
                return previous
            plan = self.append_plan(
                assignment["run_id"],
                assignment["challenge_id"],
                source="member",
                member=assignment["member"],
                diagnosis=report.progress,
                directions=report.directions,
                evidence={"report_id": report.id},
                connection=conn,
            )
            challenge = conn.execute(
                "SELECT * FROM competition_challenges WHERE id=%s",
                (assignment["challenge_id"],),
            ).fetchone()
            self._plan_event(
                conn,
                assignment["run_id"],
                "plan.reported",
                {
                    "challenge_id": assignment["challenge_id"],
                    "task_id": task_id,
                    "assignment_id": assignment["id"],
                    "signature": self.progress_signature(challenge, connection=conn),
                },
            )
            return plan

    @staticmethod
    def _check_plan_writer(conn, assignment):
        if not conn.execute(
            """SELECT a.id FROM competition_assignments a JOIN competition_runs r ON r.id=a.run_id
               WHERE a.id=%s AND a.epoch=%s AND a.lease_owner=%s AND a.released_at IS NULL
               AND a.lease_expires_at>now() AND r.status='running'""",
            (assignment["id"], assignment["epoch"], assignment["lease_owner"]),
        ).fetchone():
            raise CompetitionConflict("plan writer lost its lease")

    def begin_plan_task(self, assignment, task_id, intent_id):
        with self.plan_transaction(assignment["run_id"]) as conn:
            self._check_plan_writer(conn, assignment)
            challenge = conn.execute(
                "SELECT * FROM competition_challenges WHERE id=%s",
                (assignment["challenge_id"],),
            ).fetchone()
            sig = self.progress_signature(challenge, connection=conn)
            if "progress_sig" not in (challenge["metadata"] or {}):
                conn.execute(
                    "UPDATE competition_challenges SET metadata=metadata || %s WHERE id=%s",
                    (Jsonb({"progress_sig": sig}), challenge["id"]),
                )
            plans = self.active_plans(challenge["id"], connection=conn)
            return {
                "task_id": task_id,
                "since_sig": sig,
                "plan_ids": [
                    p["id"]
                    for p in plans
                    if p["member"] in (None, assignment["member"])
                ],
                "claimed_intents": [],
            }

    def finish_plan_task(
        self,
        assignment,
        task,
        *,
        steps,
        graph_actions=False,
        repeated_paths=(),
        status="done",
        error_kind=None,
    ):
        with self.plan_transaction(assignment["run_id"]) as conn:
            self._check_plan_writer(conn, assignment)
            challenge = conn.execute(
                "SELECT * FROM competition_challenges WHERE id=%s",
                (assignment["challenge_id"],),
            ).fetchone()
            duplicate = conn.execute(
                "SELECT event_id FROM competition_run_events WHERE run_id=%s AND kind='member_task_finished' AND payload->>'task_id'=%s",
                (assignment["run_id"], task["task_id"]),
            ).fetchone()
            if duplicate:
                return
            self._plan_event(
                conn,
                assignment["run_id"],
                "member_task_finished",
                {
                    **task,
                    "challenge_id": assignment["challenge_id"],
                    "member": assignment["member"],
                    "assignment_id": assignment["id"],
                    "steps": steps,
                    "graph_actions": bool(graph_actions),
                    "status": status,
                    "error_kind": error_kind,
                    "repeated_paths": list(repeated_paths),
                    "signature": self.progress_signature(challenge, connection=conn),
                },
            )

    def set_challenge_exhausted(
        self, run_id, challenge_id, *, now=None, connection=None
    ):
        now = now or datetime.now(timezone.utc)
        with self.plan_transaction(run_id, connection) as conn:
            row = conn.execute(
                """UPDATE competition_challenges SET state='exhausted',
                   metadata=(metadata-'retry_at') || %s WHERE id=%s AND run_id=%s
                   AND state IN ('ready','solving') RETURNING *""",
                (
                    Jsonb(
                        {
                            "exhausted_at": now.isoformat(),
                            "exhausted_reason": "graph_idle",
                        }
                    ),
                    challenge_id,
                    run_id,
                ),
            ).fetchone()
            if row:
                meta = row["metadata"]
                anchor = row.get("first_assigned_at") or now
                if isinstance(anchor, str):
                    anchor = datetime.fromisoformat(anchor)
                self._plan_event(
                    conn,
                    run_id,
                    "challenge.exhausted",
                    {
                        "challenge_id": challenge_id,
                        "reason": "graph_idle",
                        "idle_plans": meta.get("idle_plans", 0),
                        "attempts": meta.get("attempts", 0),
                        "elapsed_minutes": (now - anchor).total_seconds() / 60,
                    },
                )
            return row

    def reset_challenge_exhausted(self, run_id, *, revision):
        with self.plan_transaction(run_id) as conn:
            run = conn.execute(
                "SELECT * FROM competition_runs WHERE id=%s FOR UPDATE", (run_id,)
            ).fetchone()
            if not run or run["revision"] != revision:
                raise CompetitionConflict("stale run revision")
            if run["status"] not in {"running", "paused"}:
                raise CompetitionConflict("reset requires a running or paused run")
            rows = conn.execute(
                """UPDATE competition_challenges SET state='ready',
                   metadata=(metadata-'exhausted_at'-'exhausted_reason'-'retry_at'-'idle_since'-'recall_before_exhausted'-'exhausted_cleanup') || '{"idle_plans":0}'::jsonb
                   WHERE run_id=%s AND state='exhausted' RETURNING id""",
                (run_id,),
            ).fetchall()
            conn.execute(
                "UPDATE competition_runs SET revision=revision+1,updated_at=now() WHERE id=%s",
                (run_id,),
            )
            for row in rows:
                self._plan_event(
                    conn,
                    run_id,
                    "challenge.exhausted_reset",
                    {"challenge_id": row["id"]},
                )
            return rows

    def plan_metrics(self, run_id):
        with self.db.connect() as conn:
            outcomes = {
                r["outcome"]: int(r["n"])
                for r in conn.execute(
                    "SELECT outcome,count(*) AS n FROM competition_plans WHERE run_id=%s GROUP BY outcome",
                    (run_id,),
                ).fetchall()
            }
            events = {
                r["kind"]: int(r["n"])
                for r in conn.execute(
                    """SELECT kind,count(*) AS n FROM competition_run_events WHERE run_id=%s
                   AND (kind LIKE 'plan.%%' OR kind IN ('challenge.exhausted','challenge.exhausted_reset',
                     'challenge.binding_tightened','challenge.binding_retired','challenge.plan_reassign',
                     'challenge.plan_empty','challenge.reconsidered')) GROUP BY kind""",
                    (run_id,),
                ).fetchall()
            }
            exhausted = conn.execute(
                "SELECT count(*) AS n FROM competition_challenges WHERE run_id=%s AND state='exhausted'",
                (run_id,),
            ).fetchone()["n"]
            repeats = conn.execute(
                """SELECT count(*) AS n FROM competition_run_events WHERE run_id=%s AND kind='member_task_finished'
                                     AND jsonb_array_length(COALESCE(payload->'repeated_paths','[]'::jsonb))>0""",
                (run_id,),
            ).fetchone()["n"]
            settlements = {
                r["outcome"]: int(r["n"])
                for r in conn.execute(
                    """SELECT payload->>'outcome' AS outcome,count(*) AS n FROM competition_run_events
                   WHERE run_id=%s AND kind='plan.settled' GROUP BY payload->>'outcome'""",
                    (run_id,),
                ).fetchall()
            }
            tasks = int(
                conn.execute(
                    "SELECT count(*) AS n FROM competition_run_events WHERE run_id=%s AND kind='member_task_finished'",
                    (run_id,),
                ).fetchone()["n"]
            )
            return {
                "exhausted_challenges": int(exhausted),
                "outcomes": outcomes,
                "event_counts": events,
                "settlements": settlements,
                "ignored_rate": settlements.get("ignored", 0)
                / max(1, sum(settlements.values())),
                "ban_repeat_rate": int(repeats) / max(1, tasks),
                "binding_tightened": events.get("challenge.binding_tightened", 0),
                "binding_retired": events.get("challenge.binding_retired", 0),
                "ban_repeat_tasks": int(repeats),
            }

    def note_assignment_releases(self, conn, assignments):
        for assignment in assignments:
            if assignment["role"] == "wp":
                continue
            challenge = conn.execute(
                """SELECT c.* FROM competition_challenges c JOIN competition_runs r ON r.id=c.run_id
                                         WHERE c.id=%s AND r.status='running' AND c.state IN ('ready','solving')""",
                (assignment["challenge_id"],),
            ).fetchone()
            if not challenge:
                continue
            task = conn.execute(
                """SELECT payload->>'task_id' AS task_id FROM competition_run_events
                                    WHERE run_id=%s AND kind IN ('member_task_finished','plan.reported')
                                    AND payload->>'assignment_id'=%s ORDER BY event_id DESC LIMIT 1""",
                (assignment["run_id"], assignment["id"]),
            ).fetchone()
            self._plan_event(
                conn,
                assignment["run_id"],
                "assignment.plan_released",
                {
                    "challenge_id": challenge["id"],
                    "task_id": task["task_id"]
                    if task
                    else f"release:{assignment['id']}",
                    "signature": self.progress_signature(challenge, connection=conn),
                },
            )

from __future__ import annotations

from psycopg.types.json import Jsonb

from backend.competition.plans import plan_outcome, progress_metadata
from backend.competition.recall import recall_for_challenge
from backend.memory.recall import format_method, recall_for_project
from backend.competition.services.support import _timestamp


class CompetitionPlanningMixin:
    """Consume durable member notifications once, under the run transaction lock."""

    def _recall_tactics(self, challenge):
        runtime = getattr(self.state.config, "runtime", None)
        if getattr(runtime, "memory_inject_mode", "scheduler") == "off":
            return []
        if challenge.get("project_id") and getattr(self.state, "db", None) is not None:
            with self.state.db.connect() as conn:
                return recall_for_project(conn, challenge["project_id"], getattr(self.state, "memory", None), runtime)
        return recall_for_challenge(
            challenge,
            store=getattr(self.state, "memory", None),
            limit=getattr(runtime, "memory_recall_limit", 3),
            item_chars=getattr(runtime, "memory_recall_item_chars", 120),
            style=getattr(runtime, "memory_recall_style", "method"),
        )

    def _process_plan_events(self, run):
        for challenge in self.store.challenges(run["id"]):
            metadata = challenge["metadata"] or {}
            cursor = int(metadata.get("plan_event_cursor", 0))
            with self.state.db.connect() as conn:
                events = conn.execute(
                    """SELECT * FROM competition_run_events WHERE run_id=%s AND event_id>%s
                       AND kind IN ('member_task_finished','plan.reported','assignment.plan_released')
                       AND payload->>'challenge_id'=%s ORDER BY event_id LIMIT 200""",
                    (run["id"], cursor, challenge["id"]),
                ).fetchall()
            if not events:
                continue
            runtime = getattr(self.state.config, "runtime", None)
            threshold = getattr(runtime, "graph_idle_empty_plans", 6)
            tactics = []
            if (
                threshold
                and not metadata.get("recall_before_exhausted")
                and int(metadata.get("idle_plans", 0)) + len(events) >= threshold
            ):
                # Recall may acquire another pooled connection. Never do that while
                # holding the run lock: fenced member writers can occupy the pool.
                tactics = self._recall_tactics(challenge)
            with self.store.plan_transaction(run["id"]) as conn:
                row = conn.execute(
                    "SELECT * FROM competition_challenges WHERE id=%s FOR UPDATE",
                    (challenge["id"],),
                ).fetchone()
                cursor = int((row["metadata"] or {}).get("plan_event_cursor", 0))
                for event in events:
                    if event["event_id"] <= cursor:
                        continue
                    turn = event["payload"]
                    now = _timestamp(event["created_at"])
                    if event["kind"] == "member_task_finished":
                        for plan in self.store.active_plans(row["id"], connection=conn):
                            if plan["id"] in turn.get("plan_ids", []):
                                self._settle_plan(
                                    run,
                                    row,
                                    plan,
                                    turn.get("since_sig", {}),
                                    turn,
                                    connection=conn,
                                )
                    if row["state"] in {"ready", "solving"}:
                        row = self._note_plan_progress(
                            run,
                            row,
                            now,
                            signature=turn.get("signature"),
                            task_id=turn.get("task_id"),
                            tactics=tactics,
                            connection=conn,
                        )
                    conn.execute(
                        "UPDATE competition_challenges SET metadata=metadata || %s WHERE id=%s",
                        (Jsonb({"plan_event_cursor": event["event_id"]}), row["id"]),
                    )
        self._cleanup_exhausted(run)

    def _note_plan_progress(
        self,
        run,
        challenge,
        now,
        *,
        signature=None,
        task_id=None,
        connection=None,
        tactics=None,
    ):
        runtime = getattr(self.state.config, "runtime", None)
        threshold = getattr(runtime, "graph_idle_empty_plans", 6)
        if connection is None and tactics is None:
            tactics = self._recall_tactics(challenge)
        with self.store.plan_transaction(run["id"], connection) as conn:
            row = conn.execute(
                "SELECT * FROM competition_challenges WHERE id=%s FOR UPDATE",
                (challenge["id"],),
            ).fetchone()
            if not threshold or row["state"] not in {"ready", "solving"}:
                return row
            sig = (
                signature
                if signature is not None
                else self.store.progress_signature(row, connection=conn)
            )
            exempt = bool(
                conn.execute(
                    """SELECT 1 FROM agent_jobs WHERE project_id=%s AND state='running'
                   AND started_at<=%s::timestamptz-(%s*interval '1 second') LIMIT 1""",
                    (
                        row["project_id"],
                        now,
                        getattr(runtime, "graph_idle_job_progress_seconds", 300),
                    ),
                ).fetchone()
            )
            meta = progress_metadata(
                row["metadata"] or {},
                sig,
                now=now.isoformat(),
                exempt=exempt,
                task_id=task_id,
            )
            row = conn.execute(
                "UPDATE competition_challenges SET metadata=%s WHERE id=%s RETURNING *",
                (Jsonb(meta), row["id"]),
            ).fetchone()
            if int(meta.get("idle_plans", 0)) >= threshold:
                if not meta.get("recall_before_exhausted"):
                    conn.execute(
                        "UPDATE competition_challenges SET metadata=metadata || %s WHERE id=%s",
                        (Jsonb({"recall_before_exhausted": True}), row["id"]),
                    )
                    if tactics:
                        self.store.append_plan(
                            run["id"],
                            row["id"],
                            source="policy",
                            directions=[format_method(p) for p in tactics],
                            evidence={"recalled_methods": tactics},
                            connection=conn,
                        )
                        row = conn.execute(
                            "UPDATE competition_challenges SET metadata=metadata || '{\"idle_plans\":0}'::jsonb WHERE id=%s RETURNING *",
                            (row["id"],),
                        ).fetchone()
                        self.store._plan_event(
                            conn,
                            run["id"],
                            "challenge.reconsidered",
                            {"challenge_id": row["id"], "tactics": len(tactics)},
                        )
                        return row
                row = (
                    self.store.set_challenge_exhausted(
                        run["id"], row["id"], now=now, connection=conn
                    )
                    or row
                )
            return row

    def _settle_plan(
        self, run, challenge, plan, since_sig, turn_facts, *, connection=None
    ):
        after = turn_facts.get("signature") or self.store.progress_signature(
            challenge, connection=connection
        )
        # A plan is assessed against its creation snapshot, not arbitrary prior graph history.
        before = (plan.get("evidence") or {}).get("progress_sig", since_sig)
        outcome = plan_outcome(plan, before, after, turn_facts)
        runtime = getattr(self.state.config, "runtime", None)
        updated = self.store.settle_plan(
            plan,
            outcome,
            evidence={
                "last_task_id": turn_facts.get("task_id"),
                "last_signature": after,
            },
            refresh_misses=getattr(runtime, "plan_bind_refresh_misses", 3),
            connection=connection,
        )
        if outcome == "ignored" and updated and not updated.get("retired_at"):
            self._reinject_binding(challenge, updated, connection=connection)
        return updated

    def _reinject_binding(self, challenge, plan, *, connection=None):
        from backend.blackboard import graph_store

        bans = plan.get("ban_repeats") or []
        text = f"【约束收紧 · 第 {plan['misses']} 次】"
        text += (
            "【约束】禁止重复：" + "；".join(bans)
            if bans
            else "请认领并执行指定 Intent：" + "、".join(plan["must_intents"])
        )
        with self.store.plan_transaction(plan["run_id"], connection) as conn:
            graph_store.create_hint(conn, challenge["project_id"], text, "diamond")

    def _cleanup_exhausted(self, run):
        for row in self.store.challenges(run["id"]):
            if row["state"] != "exhausted" or (row["metadata"] or {}).get(
                "exhausted_cleanup"
            ):
                continue
            orchestrator = self.state.orchestrator
            if row.get("project_id") and orchestrator is not None:
                park = getattr(orchestrator, "park_project", None)
                if callable(park):
                    park(row["project_id"], "graph_idle")
                else:
                    orchestrator.stop_project(row["project_id"])
                self._release_project_engine(row["project_id"])
            self.store.release_challenge_assignments(run["id"], row["id"])
            if self._instance_ready(row["id"]):
                self._submit_stop(run, row, platform=self._platform_for_run(run))
            with self.state.db.connect() as conn:
                conn.execute(
                    "UPDATE competition_challenges SET metadata=metadata || '{\"exhausted_cleanup\":true}'::jsonb WHERE id=%s",
                    (row["id"],),
                )

    def steer(
        self,
        run_id,
        challenge_id,
        revision,
        *,
        directions=(),
        must_intents=(),
        ban_repeats=(),
    ):
        """Human steering creates a durable binding with validated intent ids."""
        from backend.blackboard import edge_store
        from backend.competition.store import CompetitionConflict

        with self._tick_lock, self.store.plan_transaction(run_id) as conn:
            run = conn.execute(
                "SELECT * FROM competition_runs WHERE id=%s FOR UPDATE", (run_id,)
            ).fetchone()
            if (
                not run
                or run["revision"] != revision
                or run["status"] not in {"running", "paused"}
            ):
                raise CompetitionConflict(
                    "steering requires a current running/paused run revision"
                )
            challenge = conn.execute(
                "SELECT * FROM competition_challenges WHERE id=%s AND run_id=%s",
                (challenge_id, run_id),
            ).fetchone()
            if not challenge or challenge["state"] not in {"ready", "solving"}:
                raise CompetitionConflict("challenge is not available for steering")
            for iid in must_intents:
                if edge_store.get_intent(conn, challenge["project_id"], iid) is None:
                    raise ValueError(
                        "must_intents must contain this challenge's intent ids"
                    )
            owner = conn.execute(
                "SELECT member FROM competition_assignments WHERE challenge_id=%s AND role='primary' AND released_at IS NULL",
                (challenge_id,),
            ).fetchone()
            plan = self.store.append_plan(
                run_id,
                challenge_id,
                source="human",
                member=owner["member"] if owner else None,
                directions=directions,
                must_intents=must_intents,
                ban_repeats=ban_repeats,
                connection=conn,
            )
            conn.execute(
                "UPDATE competition_runs SET revision=revision+1,updated_at=now() WHERE id=%s",
                (run_id,),
            )
        self.wake()
        return plan

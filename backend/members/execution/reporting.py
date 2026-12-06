from __future__ import annotations

import json
from typing import Any

from backend.blackboard import edge_store, graph_store, node_store
from backend.core.difficulty import (
    DIFFICULTY_RANK,
    detect_attack_surfaces,
    detect_exploit_classes,
    max_difficulty,
    normalize_difficulty,
)
from backend.core.ipc import submit_flag_candidate
from backend.core.postprocess_store import enqueue_postprocess
from backend.members.adapters import MemberAction
from backend.members.execution.support import (
    SolveResult,
    _IntentLeaseLost,
)


class MemberReportingMixin:
    """Reports, calibrated intent creation, stall detection and verified flags.

    Uses the facade-owned state and locks; do not instantiate separately.
    """

    def _submit_report(self, project_id, intent_id, action: MemberAction):
        d = self.deps
        a = dict(action.args)
        with d.db.connect() as conn:
            row = edge_store.get_intent(conn, project_id, intent_id)
            node_id = row["to_fact_id"] if row else None
            if node_id is None and row is not None:
                sources = self._intent_source_ids(conn, project_id, intent_id)
                node_id = sources[-1] if sources else None
            progress = self._string_arg(a.get("progress", ""))
            steps = self._list_arg(a.get("steps", []))
            directions = self._list_arg(a.get("directions", []))
            knowledge = self._list_arg(a.get("knowledge", []))
            intent_tag = f"intent:{intent_id}"
            if intent_tag not in knowledge:
                knowledge.append(intent_tag)
            difficulty, evidence = self._calibrate_difficulty(
                conn,
                project_id,
                intent_id,
                node_id,
                progress,
                self._string_arg(a.get("difficulty", "low")) or "low",
                steps,
                directions,
                knowledge,
            )
            for item in evidence:
                tag = f"evidence:{item}"
                if tag not in knowledge:
                    knowledge.append(tag)
            if self._should_suppress_report(conn, project_id, intent_id, node_id, difficulty, evidence):
                d.logger.project(
                    "difficulty_report_suppressed",
                    project_id,
                    member=self.name,
                    intent=intent_id,
                    difficulty=difficulty,
                    reason="unchanged_difficulty",
                )
                return None
            report = graph_store.create_report(
                conn, project_id, self.name, progress, difficulty,
                node_id, steps, directions, knowledge,
            )
            graph_store.add_link(conn, project_id, self.name, "diamond", "report")
        d.logger.project(
            "difficulty_report",
            project_id,
            member=self.name,
            difficulty=report.difficulty,
            evidence=evidence,
        )
        if d.competition_assignment is not None and callable(getattr(d.competition_store, "record_member_report", None)):
            d.competition_store.record_member_report(
                d.competition_assignment, report,
                task_id=(self._plan_task or {}).get("task_id", f"report:{report.id}"),
            )
        if d.on_report is not None:
            d.on_report(project_id, report)
        return report

    def _list_arg(self, value: Any) -> list[str]:
        if value is None:
            return []
        if isinstance(value, list):
            return [str(item) for item in value if str(item).strip()]
        text = str(value).strip()
        return [text] if text else []

    def _calibrate_difficulty(
        self,
        conn,
        project_id: str,
        intent_id: str,
        node_id: str | None,
        progress: str,
        requested: str,
        steps: list[str],
        directions: list[str],
        knowledge: list[str],
    ) -> tuple[str, list[str]]:
        level = normalize_difficulty(requested)
        evidence: list[str] = []
        reports = graph_store.list_reports(conn, project_id)
        intent_tag = f"intent:{intent_id}"
        scoped = [
            report for report in reports
            if intent_tag in report.knowledge or (node_id is not None and report.node_id == node_id)
        ]

        if "short_task_stall" in knowledge or "no_new_fact" in knowledge:
            prior_no_fact = sum(
                1 for report in scoped
                if "short_task_stall" in report.knowledge or "no_new_fact" in report.knowledge
            )
            no_fact_count = prior_no_fact + 1
            if no_fact_count >= 3:
                level = max_difficulty(level, "high")
                evidence.append(f"no_new_fact_short_tasks:{no_fact_count}")
            elif no_fact_count >= 2:
                level = max_difficulty(level, "medium")
                evidence.append(f"no_new_fact_short_tasks:{no_fact_count}")

        if "action_signature_repeat" in knowledge:
            prior_repeats = sum(1 for report in scoped if "action_signature_repeat" in report.knowledge)
            level = max_difficulty(level, "high" if prior_repeats else "medium")
            evidence.append("action_signature_repeat")

        texts = [progress, *steps, *knowledge]
        for report in scoped[-5:]:
            texts.extend([report.progress, *report.steps, *report.knowledge])
        exploit_classes = detect_exploit_classes(texts)
        if len(exploit_classes) >= 4:
            level = max_difficulty(level, "ex")
            evidence.append("distinct_exploit_classes:4+")
        elif len(exploit_classes) >= 3:
            level = max_difficulty(level, "high")
            evidence.append("distinct_exploit_classes:3")
        elif len(exploit_classes) >= 2:
            level = max_difficulty(level, "medium")
            evidence.append("distinct_exploit_classes:2")

        surface_texts = list(texts)
        surface_texts.extend(f.description for f in node_store.list_facts(conn, project_id))
        surface_texts.extend(h.content for h in graph_store.list_hints(conn, project_id))
        surface_texts.extend(a.filename for a in graph_store.list_attachments(conn, project_id))
        surfaces = detect_attack_surfaces(surface_texts)
        if len(surfaces) >= 4:
            level = max_difficulty(level, "ex")
            evidence.append("credible_attack_surfaces:4+")
        elif len(surfaces) >= 3:
            level = max_difficulty(level, "high")
            evidence.append("credible_attack_surfaces:3")
        elif len(surfaces) >= 2:
            level = max_difficulty(level, "medium")
            evidence.append("credible_attack_surfaces:2")

        if (
            DIFFICULTY_RANK[level] >= DIFFICULTY_RANK["high"]
            and len(exploit_classes) >= 2
            and len(surfaces) >= 2
            and any(item.startswith("no_new_fact_short_tasks:") for item in evidence)
        ):
            level = max_difficulty(level, "ex")
            evidence.append("combined_stuckness")

        return level, evidence

    def _should_suppress_report(
        self,
        conn,
        project_id: str,
        intent_id: str,
        node_id: str | None,
        difficulty: str,
        evidence: list[str],
    ) -> bool:
        intent_tag = f"intent:{intent_id}"
        reports = [
            report for report in graph_store.list_reports(conn, project_id)
            if report.member == self.name
            and (intent_tag in report.knowledge or (node_id is not None and report.node_id == node_id))
        ]
        if not reports:
            return False
        latest = reports[-1]
        if normalize_difficulty(latest.difficulty) != normalize_difficulty(difficulty):
            return False
        latest_evidence = {
            item.removeprefix("evidence:")
            for item in latest.knowledge
            if item.startswith("evidence:")
        }
        new_evidence = [item for item in evidence if item not in latest_evidence]
        return not new_evidence

    def _declare_intent(self, project_id, current_intent_id, action: MemberAction):
        a = action.args
        requested_from = a.get("from")
        description = self._string_arg(a.get("description", "explore")) or "explore"
        with self.deps.db.connect() as conn:
            if requested_from:
                from_ids = self._list_arg(requested_from)
                for fid in from_ids:
                    if not node_store.fact_exists(conn, project_id, fid):
                        from_ids = ["origin"]
                        break
            else:
                from_ids = self._default_intent_sources(conn, project_id, current_intent_id)
            existing = edge_store.find_similar_open_intent(conn, project_id, from_ids, description)
            if existing is not None:
                self.deps.logger.project(
                    "intent_deduped",
                    project_id,
                    member=self.name,
                    existing_intent=existing.id,
                    from_ids=from_ids,
                    description=description,
                )
                return None
            intent = edge_store.create_intent(conn, project_id, from_ids, description, self.name)
            graph_store.add_link(conn, project_id, self.name, f"intent:{intent.id}", "explore")
            self.deps.logger.project(
                "intent_declared",
                project_id,
                member=self.name,
                intent=intent.id,
                from_ids=from_ids,
                description=description,
            )
            return intent

    def _intent_source_ids(self, conn, project_id, intent_id) -> list[str]:
        rows = conn.execute(
            "SELECT fact_id FROM intent_sources WHERE intent_id = %s AND project_id = %s ORDER BY fact_id",
            (intent_id, project_id),
        ).fetchall()
        return [row["fact_id"] for row in rows]

    def _default_intent_sources(self, conn, project_id, intent_id) -> list[str]:
        current_sources = [
            fact_id
            for fact_id in self._intent_source_ids(conn, project_id, intent_id)
            if node_store.fact_exists(conn, project_id, fact_id)
        ]
        non_root_sources = [fact_id for fact_id in current_sources if fact_id not in ("origin", "goal")]
        if non_root_sources:
            return non_root_sources

        facts = [fact.id for fact in node_store.list_facts(conn, project_id) if fact.id not in ("origin", "goal")]
        if facts:
            return [facts[-1]]
        return current_sources or ["origin"]

    def _submit_stall_report(
        self,
        project_id,
        intent_id,
        category,
        step,
        *,
        difficulty_hint: str = "low",
        extra_knowledge: list[str] | None = None,
    ) -> None:
        recent = self.observations[-4:]
        progress = "Short exploration ended without a confirmed result."
        if recent:
            progress = "Short exploration observations:\n" + "\n\n".join(recent)
        knowledge = [category, "short_task_stall", "no_new_fact", *(extra_knowledge or [])]
        action = MemberAction(
            kind="report",
            thought="short task budget exhausted; sharing observations for follow-up",
            args={
                "progress": progress[:1800],
                "difficulty": difficulty_hint,
                "steps": recent or [f"Used {step} short-task actions on {category} intent."],
                "directions": [
                    "Try a different concrete approach for this intent.",
                    "Use sibling findings and avoid repeating the same command sequence.",
                ],
                "knowledge": knowledge,
            },
        )
        self._submit_report(project_id, intent_id, action)
        self.deps.logger.project(
            "member_stalled",
            project_id,
            member=self.name,
            intent=intent_id,
            steps=step,
        )

    def _record_action_signature(self, action: MemberAction) -> str | None:
        if action.kind not in {"bash", "tool", "tool_search", "memory", "memory_get", "install"}:
            return None
        sig = self._normalized_action_signature(action)
        self._recent_action_sigs.append(sig)
        count = sum(1 for item in self._recent_action_sigs if item == sig)
        if count >= 5:
            return "break"
        if count >= 3:
            return "warn"
        return None

    @staticmethod
    def _normalized_action_signature(action: MemberAction) -> str:
        """A signature that collapses *near*-duplicate actions, not just exact.

        The exact ``kind + json.dumps(args)`` signature was trivially defeated:
        a heredoc that renamed one variable, or a ``tool_search`` that swapped
        one synonym, produced a brand-new signature and slipped past the
        3-warn/5-break thresholds (observed: 28 near-duplicate heredocs and 116
        non-reused tool_search queries in one run).  Normalizing the salient
        part of each action so cosmetically different retries hash together is
        what makes the existing loop detector actually fire -- the thresholds
        and warn/break semantics are unchanged.
        """
        import re

        args = action.args if isinstance(action.args, dict) else {}
        if action.kind == "bash":
            command = str(args.get("command", ""))
            return "bash:" + MemberReportingMixin._normalize_command(command, re)
        if action.kind == "tool_search":
            query = str(args.get("query") or args.get("q") or "")
            tokens = sorted(set(re.findall(r"[a-z0-9]+", query.lower())))
            return "tool_search:" + " ".join(tokens)
        if action.kind == "tool":
            server = str(args.get("server", ""))
            tool = str(args.get("tool", ""))
            inner = args.get("args")
            inner_text = json.dumps(inner, sort_keys=True, ensure_ascii=False) if inner else ""
            return f"tool:{server}:{tool}:" + MemberReportingMixin._normalize_command(inner_text, re)
        if action.kind == "memory":
            query = str(args.get("query", ""))
            tokens = sorted(set(re.findall(r"[a-z0-9]+", query.lower())))
            return "memory:" + " ".join(tokens)
        if action.kind == "memory_get":
            return "memory_get:" + str(args.get("id", "")).strip()
        if action.kind == "install":
            manager = str(args.get("manager", ""))
            packages = args.get("packages") or []
            if isinstance(packages, list):
                packages = sorted(str(p).strip().lower() for p in packages)
            return f"install:{manager}:" + ",".join(packages)
        return action.kind + ":" + json.dumps(args, sort_keys=True, ensure_ascii=False)

    @staticmethod
    def _normalize_command(command: str, re) -> str:
        """Fold cosmetic variation out of a shell command / payload.

        Collapses whitespace, folds every integer and quoted string to a
        placeholder, and strips temp-file paths (``/tmp/xxxx``) so that two
        commands that differ only in a renamed scratch file, a changed numeric
        literal, or a reworded string literal share one signature.  This is a
        structural fingerprint, not a semantic one -- it is deliberately lossy.
        """
        text = command.strip().lower()
        text = re.sub(r"/tmp/[^\s'\"]+", "/tmp/<f>", text)
        text = re.sub(r"\b\w*scratch\w*/\S+", "<scratch>", text)
        text = re.sub(r"'[^']*'", "<s>", text)
        text = re.sub(r'"[^"]*"', "<s>", text)
        text = re.sub(r"\b0x[0-9a-f]+\b", "<n>", text)
        text = re.sub(r"\b\d+\b", "<n>", text)
        text = re.sub(r"\b([a-z_]{2,})[_]?\d+\b", r"\1", text)
        text = re.sub(r"\s+", " ", text)
        return text[:400]

    def _reset_action_signatures(self) -> None:
        self._recent_action_sigs.clear()

    def _conclude(self, project_id, intent_id, action: MemberAction) -> SolveResult:
        desc = self._string_arg(action.args.get("description", "confirmed result")) or "confirmed result"
        return self._conclude_with_description(project_id, intent_id, desc)

    def _conclude_with_description(
        self, project_id, intent_id, desc: str
    ) -> SolveResult:
        try:
            with self.deps.db.connect() as conn:
                row = edge_store.get_intent(conn, project_id, intent_id)
                if row is None or row["to_fact_id"] is not None:
                    return SolveResult(status="done", steps=0)
                fact = node_store.reserve_fact(conn, project_id, desc)
                concluded = edge_store.conclude_intent(
                    conn,
                    project_id,
                    intent_id,
                    self.name,
                    fact.id,
                    lease_owner=self.deps.lease_owner,
                    lease_token=self.deps.lease_token,
                )
                if not concluded:
                    raise _IntentLeaseLost
                node_store.insert_fact(conn, project_id, fact.id, fact.description)
                graph_store.add_link(conn, project_id, self.name, f"fact:{fact.id}", "explore")
                graph_store.touch_project(conn, project_id)
        except _IntentLeaseLost:
            return SolveResult(status="stalled", steps=0, error="intent lease lost")
        self.deps.logger.project("intent_concluded", project_id, member=self.name, intent=intent_id, fact=fact.id)
        return SolveResult(status="concluded", steps=0, fact_id=fact.id)

    def _raise_flag(self, project_id, intent_id, action: MemberAction, step) -> SolveResult:
        d = self.deps
        flag = self._string_arg(action.args.get("flag", ""))
        desc = self._string_arg(action.args.get("description", "flag captured")) or "flag captured"
        try:
            with d.db.connect() as conn:
                row = edge_store.get_intent(conn, project_id, intent_id)
                if row is None:
                    return SolveResult(status="stalled", steps=step, error="intent not found")
                if row["to_fact_id"] is not None:
                    raise _IntentLeaseLost
                if row["to_fact_id"] is None:
                    fact = node_store.reserve_fact(conn, project_id, desc)
                    concluded = edge_store.conclude_intent(
                        conn,
                        project_id,
                        intent_id,
                        self.name,
                        fact.id,
                        lease_owner=self.deps.lease_owner,
                        lease_token=self.deps.lease_token,
                    )
                    if not concluded:
                        raise _IntentLeaseLost
                    node_store.insert_fact(conn, project_id, fact.id, fact.description)
                    graph_store.add_link(conn, project_id, self.name, f"fact:{fact.id}", "explore")
                    from_fact = fact.id
                else:
                    from_fact = row["to_fact_id"]
                if getattr(d, "competition_assignment", None) is None:
                    edge_store.complete_goal_intent(
                        conn, project_id, [from_fact], desc, self.name, self.name
                    )
                candidate = submit_flag_candidate(
                    conn,
                    project_id,
                    flag,
                    source=f"member:{self.name}",
                )
                if candidate["mode"] == "verified":
                    enqueue_postprocess(conn, project_id)
                graph_store.add_link(conn, project_id, f"fact:{from_fact}", "flag", "flag")
        except _IntentLeaseLost:
            return SolveResult(status="stalled", steps=step, error="intent lease lost")
        d.logger.project("flag_found", project_id, member=self.name, flag=flag)
        if d.on_flag is not None:
            d.on_flag(project_id)
        return SolveResult(status="flag", steps=step, flag=flag, fact_id=from_fact)

from __future__ import annotations

import json
import shlex
import uuid
from contextlib import suppress
from pathlib import Path
from typing import Any

from backend.members.adapters import MemberAction
from backend.members.execution.support import (
    LIST_TOOLS_BUDGET,
    LIST_TOOLS_MAX_PAGE,
    LIST_TOOLS_PAGE_SIZE,
    SKILL_ERROR_BUDGET,
    SKILL_TOC_MAX_HEADINGS,
    TOOL_LOOKUP_BUDGET,
    DispatchResult,
    _recovery_logger,
    markdown_headings,
)
from backend.members.member_tools import SKILL_READ_LIMIT
from backend.sandbox.output import clip


class MemberKnowledgeToolsMixin:
    """Skill reading, tool lookup, repairs and command scope guards.

    Uses the facade-owned state and locks; do not instantiate separately.
    """

    def _dispatch_skill_read(
        self, project_id: str, intent_id: str, category: str, action: MemberAction
    ) -> DispatchResult:
        """Read one assigned skill's body on demand.

        The catalogue injected with the assignment is deliberately metadata
        only: a Member pays for one skill body exactly when it decides the
        detailed technique is relevant, instead of every skill up front.
        """
        store = getattr(self.deps, "skills", None)
        if store is None:
            text = "[skill_read] skills are not installed in this deployment"
            self._observe(text)
            return DispatchResult(invalid_action=True, observation=text)
        name = self._string_arg(action.args.get("name", "")).strip()
        relative = self._string_arg(action.args.get("path", "")).strip() or "SKILL.md"
        try:
            result = store.read_skill(name, relative, category=category)
        except (KeyError, ValueError, OSError) as exc:
            text = clip(
                f"[skill_read] {name or '(missing name)'}: {exc}",
                SKILL_ERROR_BUDGET,
                hint="check the skill name and path in the skills block",
            )
            self._observe(text)
            return DispatchResult(invalid_action=True, observation=text)
        content = str(result.get("content") or "")
        try:
            offset = max(0, int(action.args.get("offset", 0) or 0))
        except (TypeError, ValueError):
            offset = 0
        try:
            limit = int(action.args.get("limit", SKILL_READ_LIMIT) or SKILL_READ_LIMIT)
        except (TypeError, ValueError):
            limit = SKILL_READ_LIMIT
        limit = min(max(1, limit), SKILL_READ_LIMIT)
        chunk = content[offset:offset + limit]
        end = offset + len(chunk)
        truncated = end < len(content)
        text = self._render_skill_read(result, content, chunk, offset, end, truncated)
        # The checkpoint keeps only a locator, never the body: after a park the
        # model can read the skill again instead of receiving a 2k fragment.
        self._observe_ref(
            f"[skill_read] skill:{result['name']} path:{result['path']} "
            f"offset:{offset} chars:{len(content)}"
        )
        self.deps.logger.tool(
            "skill_read",
            project_id,
            member=self.name,
            intent=intent_id,
            name=result["name"],
            path=result["path"],
            chars=len(chunk),
            truncated=truncated,
        )
        return DispatchResult(observation=text)

    @staticmethod
    def _render_skill_read(
        result: dict[str, Any],
        content: str,
        chunk: str,
        offset: int,
        end: int,
        truncated: bool,
    ) -> str:
        """Header + heading table of contents + the requested character range.

        The header always states the exact character range and, when the read
        stopped early, the real offset to continue from. The table of contents
        is only built for the first read, so a continuation page spends its
        budget on the body instead of repeating the map.
        """
        total = len(content)
        if truncated:
            header = (
                f"[skill:{result['name']}] {result['path']} "
                f"(chars {offset}-{end}/{total}; call skill_read with offset={end} "
                "to continue, or pass path=<resource> for another file in this skill)"
            )
        else:
            header = (
                f"[skill:{result['name']}] {result['path']} "
                f"(chars {offset}-{end}/{total})"
            )
        lines = [header]
        if offset == 0:
            headings = markdown_headings(content)
            if headings:
                lines.append("Table of contents (Markdown headings):")
                for heading_offset, level, title in headings[:SKILL_TOC_MAX_HEADINGS]:
                    lines.append(
                        f"  {'  ' * (level - 1)}{'#' * level} {title} @ {heading_offset}"
                    )
                if len(headings) > SKILL_TOC_MAX_HEADINGS:
                    lines.append(
                        f"  ... {len(headings) - SKILL_TOC_MAX_HEADINGS} more headings"
                    )
        if chunk:
            lines.append("")
            lines.append(chunk)
        if truncated:
            lines.append(
                f"\n...[truncated; call skill_read with offset={end} to continue, "
                "or pass path=<resource> for another file in this skill]\n"
            )
        return "\n".join(lines)

    def _dispatch_tool_lookup(
        self, project_id: str, category: str, action: MemberAction
    ) -> DispatchResult:
        """Answer list_tools/get_tool straight from the registry.

        This used to require an MCP hop to the in-process "tools" server, which
        forced the model to name a server and gave the provider nothing to
        validate. The records returned here are the same ones that server
        produced; the MCP transport is no longer part of the model surface.
        """

        d = self.deps
        available = self._available_mcp_names()
        if action.kind == "list_tools":
            listed = [
                tool.to_dict()
                for tool in d.registry.exposed_for(category, available_mcps=available)
            ]
            offset, limit = self._tool_page_range(action)
            total = len(listed)
            page = listed[offset:offset + limit]
            while True:
                next_offset = offset + len(page) if offset + len(page) < total else None
                text = json.dumps(
                    {"items": page, "total": total, "next_offset": next_offset},
                    ensure_ascii=False,
                )
                # The page must stay valid JSON, so shrink it rather than
                # cutting the serialized document. A single oversized record is
                # still returned intact; paging past it necessarily resumes at
                # the next index.
                if len(text) <= LIST_TOOLS_BUDGET or len(page) <= 1:
                    break
                page = page[:-1]
            d.logger.tool(
                "list_tools",
                project_id,
                member=self.name,
                category=category,
                count=len(page),
                total=total,
                offset=offset,
            )
        else:
            name = self._string_arg(action.args.get("name", "")).strip()
            tool = d.registry.get(name, available_mcps=available) if name else None
            if tool is None:
                text = json.dumps({"error": f"no tool named {name}"}, ensure_ascii=False)
            else:
                text = json.dumps(
                    {
                        "name": tool.name,
                        "exec": tool.exec,
                        "path": tool.path,
                        "when_to_use": tool.when_to_use,
                    },
                    ensure_ascii=False,
                )
            text = clip(
                text,
                TOOL_LOOKUP_BUDGET,
                hint="call list_tools to page the catalog or get_tool for one record",
            )
            d.logger.tool(
                "get_tool",
                project_id,
                member=self.name,
                name=name,
                found=tool is not None,
            )
        self._observe(text)
        return DispatchResult(observation=text)

    @staticmethod
    def _tool_page_range(action: MemberAction) -> tuple[int, int]:
        try:
            offset = max(0, int(action.args.get("offset", 0) or 0))
        except (TypeError, ValueError):
            offset = 0
        try:
            limit = int(action.args.get("limit", LIST_TOOLS_PAGE_SIZE) or LIST_TOOLS_PAGE_SIZE)
        except (TypeError, ValueError):
            limit = LIST_TOOLS_PAGE_SIZE
        return offset, min(max(1, limit), LIST_TOOLS_MAX_PAGE)

    def _available_mcp_names(self) -> list[str]:
        names = list(dict.fromkeys(self.deps.mcps.names()))
        if getattr(self.deps, "competition_assignment", None) is not None:
            names = [name for name in names if name.lower() != "memory"]
        return names

    def _dispatch_repair(self, project_id, intent_id, category, action, step) -> DispatchResult:
        """Audited, self-rolling-back repair of the container toolchain overlay."""

        from backend.pentest import overlay

        if category != "pentest":
            return DispatchResult(invalid_action=True, observation="tool repair is a pentest-only tool")
        args = action.args or {}
        smoke = str(args.get("smoke", "") or "").strip()
        try:
            path = overlay.normalize_path(args.get("path", ""))
            content = overlay.validate_content(args.get("content", ""))
            if not smoke:
                raise overlay.RepairRejected("a smoke command is required")
        except overlay.RepairRejected as exc:
            return DispatchResult(invalid_action=True, observation=str(exc))

        sandbox = self.deps.sandbox
        token = uuid.uuid4().hex[:12]
        staged = f".ipc-repair/{token}"
        workdir = getattr(sandbox, "workdir", "/workspace/shared")
        staged_abs = f"{workdir}/{staged}"
        try:
            sandbox.write_file(staged, content)
            before = sandbox.exec(f"cat {shlex.quote(path)} 2>/dev/null", timeout=20).stdout
        except Exception as exc:  # noqa: BLE001
            return DispatchResult(invalid_action=True, observation=f"staging the repair failed: {exc}")

        meta = overlay.plan(before, content)

        script = "\n".join([
            "set -uo pipefail",
            f"path={shlex.quote(path)}",
            f"staged={shlex.quote(staged_abs)}",
            f"smoke={shlex.quote(smoke)}",
            'backup="/tmp/.ipc-repair.$$"',
            "existed=0",
            'if [ -f "$path" ]; then existed=1; cp -a "$path" "$backup"; fi',
            'before=$(sha256sum "$path" 2>/dev/null | cut -d" " -f1 || true)',
            'mkdir -p "$(dirname "$path")"',
            'if ! cp "$staged" "$path"; then echo IPC_REPAIR_STAGE_FAILED; exit 3; fi',
            'after=$(sha256sum "$path" | cut -d" " -f1)',
            'if bash -lc "$smoke" >/tmp/.ipc-smoke.log 2>&1; then',
            '  echo "IPC_REPAIR_OK before=$before after=$after"',
            "else",
            '  if [ "$existed" = 1 ]; then cp -a "$backup" "$path"; else rm -f "$path"; fi',
            '  echo "IPC_REPAIR_ROLLED_BACK before=$before after=$after"',
            "  tail -n 5 /tmp/.ipc-smoke.log 2>/dev/null || true",
            "fi",
            'rm -f "$backup"',
        ])
        try:
            result = sandbox.exec(script, timeout=180)
        except Exception as exc:  # noqa: BLE001
            return DispatchResult(invalid_action=True, observation=f"repair did not run: {exc}")
        finally:
            with suppress(Exception):
                sandbox.exec(f"rm -f {shlex.quote(staged_abs)}", timeout=10)

        output = getattr(result, "stdout", "") or ""
        ok = "IPC_REPAIR_OK" in output
        self.deps.logger.project(
            "member_tool_repair",
            project_id,
            path=path,
            member=self.name,
            intent=intent_id,
            smoke=smoke[:200],
            rolled_back=not ok,
            sha256_before=meta["sha256_before"],
            sha256_after=meta["sha256_after"],
            bytes_before=meta["bytes_before"],
            bytes_after=meta["bytes_after"],
        )
        if not ok:
            return DispatchResult(
                invalid_action=True,
                observation="repair smoke test failed; the overlay was restored.\n" + output[-1500:],
            )
        return DispatchResult(
            graph_action="tool_repair",
            observation=(
                f"repaired {path} (sha256 {meta['sha256_after']}); the smoke test passed. "
                "The change lives only in this container's overlay."
            ),
        )

    def _guard_check(self, category, project_id, action, dispatched) -> list[dict]:
        """Detection layer for the NEVER block (Pentest mode only)."""

        if category != "pentest":
            return []
        from backend.pentest import guard

        arguments = getattr(action, "args", None)
        command = ""
        if isinstance(arguments, dict):
            command = " ".join(
                str(arguments.get(key, "")) for key in ("command", "url", "query", "pattern")
            )
        text = f"{getattr(action, 'kind', '')} {command}"
        if not str(getattr(action, "kind", "")).startswith("pentest_"):
            text += " " + str(getattr(dispatched, "observation", "") or "")[:4000]
        return guard.scan(text, denylist=self._pentest_denylist(project_id))

    @staticmethod
    def _guard_error(hits: list[dict]) -> str:
        from backend.pentest import guard

        return guard.blocked_error(hits)

    def _load_state_doc(self, deps) -> str:
        """T3: the latest scheduling STATE for this project, if one exists."""

        from backend.pentest import state_doc

        evidence_dir = getattr(deps, "evidence_dir", None)
        if evidence_dir is None:
            return ""
        try:
            return state_doc.read_latest_text(Path(evidence_dir).parent / "state", max_chars=8000)
        except Exception:
            _recovery_logger.debug("state doc read failed", exc_info=True)
            return ""

    def _pentest_denylist(self, project_id: str) -> list[str]:
        """Concrete hosts the task must never touch, from the project's Setup."""

        import json as _json

        entries: list[str] = []
        try:
            with self.deps.db.connect() as conn:
                row = conn.execute(
                    "SELECT data FROM pentest_records WHERE project_id=%s AND kind=%s LIMIT 1",
                    (project_id, "config"),
                ).fetchone()
            if row is not None:
                data = row["data"]
                if isinstance(data, str):
                    data = _json.loads(data)
                for item in (data or {}).get("denylist", []) or []:
                    text = str(item).strip()
                    if text:
                        entries.append(text)
        except Exception:
            _recovery_logger.debug("denylist read failed", exc_info=True)
        return entries[:20]

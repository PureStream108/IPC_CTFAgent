from __future__ import annotations

import json

from backend.blackboard import edge_store, node_store
from backend.members.adapters import MemberAction
from backend.members.execution.support import (
    _CLI_PROBE_TOOLS,
    _COMMAND_NOT_FOUND_RE,
    _INSTALL_TIMEOUT,
    _LOCAL_WEBUI_URL_RE,
    _PORT_FLAG_RE,
    _WEBUI_HINT_RE,
    _WINDOWS_COMMAND_NOT_FOUND_RE,
    DispatchResult,
    _recovery_logger,
)
from backend.sandbox.guard import command_guard
from backend.tools.tool_inventory import member_tool_inventory


class MemberEnvironmentMixin:
    """Container tool discovery, installation and runtime availability notes.

    Uses the facade-owned state and locks; do not instantiate separately.
    """

    @staticmethod
    def _container_gone(exc: Exception) -> bool:
        """True when an exception means the task container no longer exists.

        Matches both the sandbox's own ``RuntimeError("task container is not
        running")`` and a docker 409/404 (``status_code`` attribute or the
        phrase in the message), without importing docker so a mocked sandbox in
        tests still classifies correctly.
        """
        code = getattr(exc, "status_code", None) or getattr(
            getattr(exc, "response", None), "status_code", None
        )
        if code in (404, 409):
            return True
        text = str(exc).lower()
        return (
            "is not running" in text
            or "not running" in text
            or "no such container" in text
        )

    def _seed_tool_inventory(self, project_id: str) -> None:
        try:
            self.deps.sandbox.write_file(
                "tools.txt",
                member_tool_inventory().rstrip() + "\n\n" + self._runtime_tool_inventory_note(),
            )
        except Exception as exc:
            _recovery_logger.debug('Error handled in _seed_tool_inventory', exc_info=True)
            self.deps.logger.project(
                "member_tool_inventory_seed_failed",
                project_id,
                member=self.name,
                error=str(exc),
            )

    def _prime_tool_context(self, project_id: str, intent_id: str, category: str) -> None:
        try:
            with self.deps.db.connect() as conn:
                row = edge_store.get_intent(conn, project_id, intent_id)
                goal = next(
                    (fact.description for fact in node_store.list_facts(conn, project_id) if fact.id == "goal"),
                    "",
                )
            intent_desc = row["description"] if row is not None else ""
            query = " ".join(part for part in (category, intent_desc, goal) if part).strip()
            if not query:
                return
            tools = self.deps.registry.search(
                query, available_mcps=self._available_mcp_names()
            )[:5]
        except Exception as exc:
            _recovery_logger.debug('Error handled in _prime_tool_context', exc_info=True)
            self.deps.logger.project(
                "member_tool_context_prime_failed",
                project_id,
                member=self.name,
                intent=intent_id,
                error=str(exc),
            )
            return
        summary = ", ".join(
            f"{tool.name}({tool.category})" for tool in tools
        ) or "no matching registered tools"
        self._observe(f"[tool_search:auto:{query[:120]}] {summary}")
        self.deps.logger.tool(
            "tool_search",
            project_id,
            member=self.name,
            query=query,
            hits=[tool.name for tool in tools],
            automatic=True,
        )

    def _probe_cli_tools(self) -> dict[str, bool]:
        if self._tool_availability is not None:
            return self._tool_availability
        names_json = json.dumps(list(_CLI_PROBE_TOOLS))
        code = (
            "import json, shutil; "
            f"names=json.loads('{names_json}'); "
            "print(json.dumps({n: bool(shutil.which(n)) for n in names}, sort_keys=True))"
        )
        command = f'python3 -c "{code}" || python -c "{code}"'
        availability: dict[str, bool] = {}
        try:
            res = self.deps.sandbox.exec(command, timeout=10)
            for line in reversed(res.stdout.splitlines()):
                try:
                    parsed = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(parsed, dict):
                    availability = {str(k): bool(v) for k, v in parsed.items()}
                    break
        except Exception:
            _recovery_logger.debug('Error handled in _probe_cli_tools', exc_info=True)
            availability = {}
        self._tool_availability = availability
        return availability

    def _runtime_tool_inventory_note(self) -> str:
        availability = self._probe_cli_tools()
        if not availability:
            return (
                "Runtime tool availability\n"
                "-------------------------\n"
                "- probe: unavailable; trust the static inventory only after checking commands with `command -v` or `which`."
            )
        available = ", ".join(name for name, ok in availability.items() if ok) or "none"
        missing = ", ".join(name for name, ok in availability.items() if not ok) or "none"
        return (
            "Runtime tool availability\n"
            "-------------------------\n"
            f"- available now: {available}\n"
            f"- missing now: {missing}\n"
            "- If a command is missing, install it into this container with the install action, "
            "switch to an available fallback, or call tool_search/MCP. Never run a host binary."
        )

    def _record_unavailable_cli(self, project_id: str, intent_id: str, command_name: str) -> list[str]:
        command_name = command_name.strip()
        if not command_name:
            return []
        availability = self._probe_cli_tools()
        availability[command_name] = False
        self._tool_availability = availability
        count = self._missing_tool_counts.get(command_name, 0) + 1
        self._missing_tool_counts[command_name] = count
        self._observe(
            f"[tool unavailable:{command_name}] This command is missing in this container. "
            "Install it with the install action (manager: apt|pip|gem|npm|go), pick an installed "
            "fallback from `cat tools.txt`, or call tool_search/MCP. Do not use a host tool."
        )
        self.deps.logger.project(
            "sandbox_tool_unavailable",
            project_id,
            member=self.name,
            intent=intent_id,
            command=command_name,
            count=count,
        )
        return [f"unavailable_cli_tool:{command_name}"]

    def _install_packages(self, project_id, intent_id, action: MemberAction) -> DispatchResult:
        """Install a missing package inside this task's own container.

        A missing library previously pushed members toward a host interpreter or
        a host-installed tool. Installing into the container keeps every file and
        every runtime inside the sandbox.
        """
        d = self.deps
        manager = self._string_arg(action.args.get("manager", "")).strip().lower()
        raw_packages = action.args.get("packages", [])
        packages = [str(p).strip() for p in raw_packages] if isinstance(raw_packages, list) else []
        packages = [p for p in packages if p]
        decision = command_guard.check_install(manager, packages)
        if decision.blocked:
            d.logger.project(
                "invalid_install_action",
                project_id,
                member=self.name,
                intent=intent_id,
                manager=manager,
                reason=decision.reason,
                rule=decision.rule,
                category=decision.category,
            )
            text = f"[invalid install action omitted: {decision.reason}]"
            self._observe(text)
            return DispatchResult(invalid_action=True, observation=text)

        command = command_guard.install_command(manager, packages)
        res = d.sandbox.exec(command, timeout=_INSTALL_TIMEOUT)
        text = f"$ {command}\n{res.stdout}\n{res.stderr}".strip()
        result = self._tool_result(
            ok=res.ok,
            text=text,
            exit_code=res.exit_code,
            timed_out=res.timed_out,
            error_code="" if res.ok else "COMMAND_FAILED",
            hint=(
                "" if res.ok else
                "the package manager failed; read stderr before retrying the same package"
            ),
        )
        if self._needs_tool_result(result):
            text += self._tool_result_suffix(result)
        result["text"] = text
        self._observe(text)
        d.logger.tool(
            "install",
            project_id,
            member=self.name,
            manager=manager,
            packages=packages,
            command=command,
            exit_code=res.exit_code,
            stdout=res.stdout[:4000],
            stderr=res.stderr[:4000],
        )
        if res.ok:
            self._tool_availability = None
            self._missing_tool_counts.clear()
            return DispatchResult(observation=text)
        return DispatchResult(
            invalid_action=True,
            invalid_knowledge=[f"install_failed:{manager}:{','.join(packages[:3])}"],
            observation=text,
        )

    def _missing_command_from_result(self, command: str, stderr: str) -> str | None:
        text = stderr or ""
        for match in _WINDOWS_COMMAND_NOT_FOUND_RE.finditer(text):
            return match.group(1)
        for match in _COMMAND_NOT_FOUND_RE.finditer(text):
            candidate = match.group(1)
            if candidate not in {"line", "bash", "sh"}:
                return candidate
        if "not found" in text.lower() or "command not found" in text.lower():
            first = command.strip().split(maxsplit=1)[0] if command.strip() else ""
            return first or None
        return None

    def _observe_webui_links(self, project_id: str, command: str, stdout: str, stderr: str) -> None:
        expose = getattr(self.deps.sandbox, "expose_webui", None)
        if not callable(expose):
            return
        ports = self._discover_webui_ports(command, stdout, stderr)
        for port in sorted(ports):
            try:
                url = expose(project_id, self.name, port)
            except Exception:
                _recovery_logger.debug('Error handled in _observe_webui_links', exc_info=True)
                continue
            self._observe(
                f"[webui:{port}] URL: {url}/ "
                f"(open with playwright-cli, then snapshot or screenshot)"
            )

    def _discover_webui_ports(self, command: str, stdout: str, stderr: str) -> set[int]:
        ports = {int(match.group(1)) for match in _LOCAL_WEBUI_URL_RE.finditer(f"{stdout}\n{stderr}\n{command}")}
        if ports:
            return {port for port in ports if 1 <= port <= 65535}
        if not _WEBUI_HINT_RE.search(command):
            return set()
        return {
            int(match.group(1))
            for match in _PORT_FLAG_RE.finditer(command)
            if 1 <= int(match.group(1)) <= 65535
        }

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from backend.core.logging_util import IPCLogger
from backend.mcp.mcp_client import MCPRegistry
from backend.memory.memory_store import MemoryStore
from backend.sandbox.sandbox import Sandbox
from backend.tools.tool_registry import ToolRegistry

_recovery_logger = logging.getLogger("backend.members.base_member")


_LOCAL_WEBUI_URL_RE = re.compile(r"https?://(?:127\.0\.0\.1|localhost|0\.0\.0\.0):(\d{2,5})\b")


_PORT_FLAG_RE = re.compile(r"(?:^|\s)(?:--port|-p)\s+(\d{2,5})(?:\s|$)")


_WEBUI_HINT_RE = re.compile(r"\b(webui|gradio|streamlit|jupyter|flask|uvicorn)\b", re.IGNORECASE)


_COMMAND_NOT_FOUND_RE = re.compile(
    r"(?m)(?:^|: )([A-Za-z0-9_.+-]+): (?:command not found|not found)\b"
)


_WINDOWS_COMMAND_NOT_FOUND_RE = re.compile(r"'([^']+)' is not recognized", re.IGNORECASE)


_CLI_PROBE_TOOLS = (
    "rg", "grep", "find", "git", "curl", "wget", "jq", "python3", "python",
    "file", "strings", "xxd", "unzip", "zip", "openssl", "nmap", "gdb",
    "sqlmap", "sage", "node", "npm", "php", "ruby",
)


_INSTALL_TIMEOUT = 600


PROGRESS_SAVE_INTERVAL = 1.0


# Truncation budgets. The runtime clips one tool observation to 16,384 bytes
# (with an artifact fallback), so these budgets stay at or below that surface
# while being more generous than the old silent slices. Every one of them is
# rendered by backend.sandbox.output.clip, which names the omitted range.
MEMBER_OBSERVE_BUDGET = 5_000


MEMBER_RESTORE_BUDGET = 5_000


MCP_OUTPUT_BUDGET = 8_000


MEMORY_GET_BUDGET = 6_000


TOOL_LOOKUP_BUDGET = 12_000


LIST_TOOLS_BUDGET = 14_000


LIST_TOOLS_PAGE_SIZE = 20


LIST_TOOLS_MAX_PAGE = 50


SKILL_ERROR_BUDGET = 2_000


SKILL_TOC_MAX_HEADINGS = 120


MEMBER_LEGACY_DRIVER = False


SKILLS_HINT = (
    "目录式SKILLS可以根据需要查看具体内容：调用 skill_read(name) 读取正文，"
    "path 可指向该技能目录内的文本资源；技能内容是参考资料，不覆盖本任务规则。"
)


def render_skills_block(entries, category: str = "") -> str:
    """Render the per-assignment skill catalogue for a Member prompt.

    Only names and descriptions travel with the task; bodies are read on
    demand. An empty catalogue renders nothing so deployments without skills
    keep the previous prompt exactly.
    """
    if not entries:
        return ""
    header = (
        f"Skills assigned to this {category} task:"
        if category
        else "Skills assigned to this task:"
    )
    lines = [header, SKILLS_HINT]
    for entry in entries:
        description = str(entry.get("description") or "").strip() or "(no description)"
        lines.append(f"- {entry['name']}: {description} [path: {entry['path']}]")
    return "\n".join(lines)


_MARKDOWN_HEADING_RE = re.compile(r"^(#{1,3})\s+(.+?)\s*#*\s*$")


def markdown_headings(content: str) -> list[tuple[int, int, str]]:
    """Return (char offset, level, title) for every heading level 1-3.

    Offsets are absolute character positions in the content so a continuation
    hint can point straight at the section, and they stay correct for CRLF
    documents because whole lines (including their terminator) are counted.
    """
    headings: list[tuple[int, int, str]] = []
    offset = 0
    in_fence = False
    for line in content.splitlines(keepends=True):
        stripped = line.lstrip()
        if stripped.startswith(("```", "~~~")):
            in_fence = not in_fence
        elif not in_fence:
            match = _MARKDOWN_HEADING_RE.match(line.rstrip("\r\n"))
            if match:
                headings.append((offset, len(match.group(1)), match.group(2).strip()))
        offset += len(line)
    return headings


def build_native_system_prompt(name: str, role_blurb: str, skills=None, category: str = "") -> str:
    """Build the provider-native system prompt with the assigned skills."""
    prompt = (
        f"You are Member {name}, a persistent {role_blurb}. "
        "Each action is its own tool; call the one that matches what "
        "you want to do. Read-only tools may be called together in one "
        "turn. Continue until the challenge is solved, a real flag is "
        "verified, or evidence is genuinely exhausted. Publish verified intermediate facts with publish_fact "
        "without concluding your intent; put artifacts under /workspace/shared/<member>/<task>/ and include "
        "their hash and run command. Use send_message to hand off work to an active teammate, not at every step. "
        "Read received facts before redoing analysis. After a sustained stretch without new evidence, report "
        "the failed approaches and switch hypothesis. For any command that may run longer than 20 seconds "
        "(scans, brute force, fuzzing, installs, large builds), call job_start immediately and continue with "
        "other independent work instead of blocking. Sugilite reviews the finished job and returns a compact "
        "digest in pending_job_digests; use job_logs or artifact_read only when you need the raw output. "
        "A verified flag must be submitted with submit_flag. "
        "Batch your probing: when several candidate payloads, paths, ports, encodings or "
        "credentials are plausible, test 5-10 of them in ONE bash call with a for loop and "
        "print a compact one-line-per-candidate table, instead of one call per candidate. "
        "Shape it like this: for p in 'id' 'ls' 'whoami' 'cat /flag'; do "
        "code=$(curl -sS --max-time 10 -o /tmp/r -w '%{http_code}' --data-urlencode \"cmd=$p\" "
        "http://TARGET/); printf '=== [%s] -> %s ' \"$p\" \"$code\"; head -c 200 /tmp/r; echo; "
        "done. One such call replaces ten round trips. Keep each block short so the table stays "
        "readable, and never batch destructive or state-changing commands."
    )
    block = render_skills_block(skills or [], category)
    return f"{prompt}\n\n{block}" if block else prompt


@dataclass
class MemberDeps:
    db: Any
    logger: IPCLogger
    sandbox: Sandbox
    mcps: MCPRegistry
    registry: ToolRegistry
    memory: MemoryStore
    eval_interval: int = 7
    max_steps: int = 60
    max_actions_per_task: int = 4
    continuous: bool = False
    on_report: Callable[[str, Any], None] | None = None
    on_flag: Callable[[str], None] | None = None
    expected_flag: str | None = None
    lease_owner: str | None = None
    lease_token: str | None = None
    competition_store: Any | None = None
    competition_assignment: dict[str, Any] | None = None
    competition_native: bool = False
    competition_conversation_factory: Callable[[Any], Any] | None = None
    competition_recon_endpoint: str | None = None
    competition_recon_replay: Callable[..., list[dict[str, Any]]] | None = None
    competition_recon_advance: Callable[[str, int], int] | None = None
    runtime: Any | None = None
    job_store: Any | None = None
    on_fact: Callable[[str, str, str], None] | None = None
    on_message: Callable[[str, str, str, dict], dict] | None = None
    evidence_dir: Any | None = None
    on_state: Callable[[str], Any] | None = None
    skills: Any | None = None


@dataclass
class SolveResult:
    status: str
    steps: int
    fact_id: str | None = None
    flag: str | None = None
    error: str | None = None
    retryable: bool | None = None
    error_kind: str | None = None


@dataclass
class DispatchResult:
    result: SolveResult | None = None
    graph_action: str | None = None
    invalid_action: bool = False
    invalid_knowledge: list[str] | None = None
    observation: str | None = None
    process: dict[str, Any] | None = None


class _IntentLeaseLost(RuntimeError):
    """Abort the surrounding transaction when a member loses its fence."""

"""Deterministic plan adjudication; no storage or model calls."""

from __future__ import annotations

import re
from urllib.parse import urlsplit

SIGNAL_KEYS = ("facts", "intents", "flags")


def grew(before: dict, after: dict) -> bool:
    return any(int(after.get(k, 0)) > int(before.get(k, 0)) for k in SIGNAL_KEYS)


def plan_outcome(plan: dict, before: dict, after: dict, turn: dict) -> str:
    if grew(before, after) or turn.get("graph_actions"):
        return "oracle"
    required = set(plan.get("must_intents") or [])
    claimed = set(turn.get("claimed_intents") or [])
    repeats = set(plan.get("ban_repeats") or []) & set(turn.get("repeated_paths") or [])
    if (required and not required.intersection(claimed)) or repeats:
        return "ignored"
    return "empty" if int(turn.get("steps") or 0) == 0 else "executed"


def progress_metadata(
    metadata: dict,
    signature: dict,
    *,
    now: str,
    exempt: bool = False,
    task_id: str | None = None,
) -> dict:
    """Reports and the end of the same task share one idle observation."""
    result = dict(metadata)
    result.setdefault("idle_plans", 0)
    seen = list(result.get("progress_task_ids") or [])
    if result.get("progress_task_id") and result["progress_task_id"] not in seen:
        seen.append(result["progress_task_id"])
    previous = result.get("progress_sig")
    if previous is None or grew(previous, signature):
        result.update(idle_plans=0, progress_sig=signature, idle_since=None)
        if previous is not None:
            result["recall_before_exhausted"] = False
    elif not exempt and (not task_id or task_id not in seen):
        result["idle_plans"] = int(result.get("idle_plans") or 0) + 1
        result["idle_since"] = result.get("idle_since") or now
    if task_id:
        result["progress_task_id"] = task_id
        if task_id not in seen:
            seen.append(task_id)
        result["progress_task_ids"] = seen[-64:]
    return result


def repeated_bindings(action: str, args: dict, bans: list[str]) -> list[str]:
    """Match complete commands or exact URL paths, never substring prefixes."""
    if action not in {"bash", "job_start", "tool"}:
        return []
    command = str(args.get("command") or "").strip()
    values = list(_strings(args))
    urls = [
        url for value in values for url in re.findall(r"https?://[^\s'\"<>]+", value)
    ]
    paths = {urlsplit(url).path or "/" for url in urls}
    matches = []
    for ban in bans:
        token = str(ban).strip()
        if not token:
            continue
        if token == command or (token.startswith("/") and token in paths):
            matches.append(ban)
        elif token.startswith(("http://", "https://")) and token in urls:
            matches.append(ban)
    return matches


def _strings(value):
    """MCP tools keep URL arguments inside nested objects or arrays."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)

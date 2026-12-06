from __future__ import annotations

import hashlib
import logging
import os
from datetime import datetime
from typing import Any

_recovery_logger = logging.getLogger("backend.competition.service")


def writeups_enabled() -> bool:
    """Whether solved challenges get a writeup during a competition run.

    A scored benchmark gets nothing from one: the platform scores flags, while
    a writeup spends a model call and, for the duration of the job, one of the
    Member seats the scheduler would otherwise use as a helper. Deployments
    that want the artifact (an operator-driven contest, a report) keep the
    default; a timed benchmark sets IPC_WP_JOBS=0.
    """

    value = os.environ.get("IPC_WP_JOBS")
    if value is None or not value.strip():
        return True
    return value.strip().lower() in {"1", "true", "yes", "on"}


PARK_DIGEST_SYSTEM_PROMPT = (
    "You are the handoff writer between two attempts at the same CTF challenge. "
    "The previous attempt ended early; its container is gone but its transcript survives. "
    "The next attempt starts in a clean container and may be a different Member. "
    "Report only what the transcript proves. Quote exact paths, commands, ports, hashes and credentials. "
    "A wrong fact in a handoff is worse than an empty one."
)


def _fallback_park_digest(row: dict, events: list[dict], attempts: int, backoff: int) -> str:
    """Deterministic note used when no model is configured or the call fails."""

    commands: list[str] = []
    for event in events:
        payload = event.get("payload") or {}
        if not isinstance(payload, dict):
            continue
        arguments = payload.get("arguments") or payload.get("args") or {}
        if isinstance(arguments, dict):
            command = str(arguments.get("command") or "").strip()
            if command:
                commands.append(command.replace(chr(10), " ")[:140])
    metadata = row.get("metadata") or {}
    address = ""
    for key in ("container_addr", "container_address", "entry", "address"):
        value = metadata.get(key)
        if isinstance(value, (list, tuple)) and value:
            address = ", ".join(str(item) for item in value)
            break
        if isinstance(value, str) and value.strip():
            address = value.strip()
            break
    lines = [
        "【park 交接 · 第 " + str(int(attempts)) + " 次】" + str(row.get("external_id") or ""),
        "【已确认事实】本次尝试已被回收，冷却约 " + str(int(backoff))
        + " 分钟后重试；容器已关闭，工作区文件与会话记录保留。会话事件数：" + str(len(events)) + "。",
        "【已排除方向】见下列失败命令与会话记录；不要重复已证明不通的方向。",
        "【最后命令与输出】",
    ]
    for command in commands[-6:]:
        lines.append("- " + command)
    if not commands:
        lines.append("- （未能从会话中提取命令，请先读 /workspace/shared 下的证据文件）")
    lines.append("【容器地址与端口】" + (
        address or "容器已关闭，地址已回收；重试会拿到新地址。"
    ))
    lines.append("【下一步建议】先复核 /workspace/shared 证据，再选一条与上述命令不重复的方向。")
    return chr(10).join(lines)


def _env_int(name: str, default: int, low: int, high: int) -> int:
    try:
        value = int(os.environ.get(name, "") or default)
    except ValueError:
        return default
    return max(low, min(high, value))


def hint_at_attempt() -> int:
    """Which park buys the platform hint. 0 disables buying entirely.

    Two parks means the challenge already burned 45 minutes plus a ten minute
    cooldown and came back, so the next attempt is the right place to spend a
    score fraction on a hint. IPC_HINT_AT_ATTEMPT=1 buys at the first park
    instead (55 minutes earlier).
    """

    return _env_int("IPC_HINT_AT_ATTEMPT", 2, 0, 9)


def hint_min_remaining_minutes() -> int:
    """Never buy a hint that the run has no window left to use."""

    return _env_int("IPC_HINT_MIN_REMAINING_MINUTES", 45, 0, 600)


def park_digests_enabled() -> bool:
    """Whether a parked challenge gets a consolidated handoff note.

    Parking closes the container but keeps the transcript, so the cooldown is
    dead time unless something turns that transcript into a short brief the
    next attempt reads first. IPC_WP_JOBS=0 (a scored benchmark) does not turn
    this off: the digest costs one small call and saves a whole re-exploration.
    Set IPC_PARK_DIGEST=0 to disable it entirely.
    """

    value = os.environ.get("IPC_PARK_DIGEST")
    if value is None or not value.strip():
        return True
    return value.strip().lower() in {"1", "true", "yes", "on"}


TERMINAL_RUN_STATES = {"finished", "stopped"}


def _timestamp(value: str | datetime | None) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _select_discovered(discovered: list, select: list[str] | None) -> list:
    """Limit one run to explicitly requested challenges.

    ``None`` keeps every discovered challenge; an explicit list must be a
    subset of the preflight result so a typo cannot silently start a run with
    fewer challenges than the operator asked for.
    """
    if select is None:
        return discovered
    wanted = {str(item) for item in select}
    available = {item.external_id for item in discovered}
    missing = sorted(wanted - available)
    if missing:
        raise ValueError(
            "selected challenges are not available: " + ", ".join(missing)
        )
    return [item for item in discovered if item.external_id in wanted]


def _selected_external_ids(run: dict) -> set[str] | None:
    """Return the run's durable challenge selection, if one was requested."""

    snapshot = run.get("config_snapshot") or {}
    selected = snapshot.get("selected_external_ids")
    if selected is None:
        return None
    return {str(item) for item in selected}


def _safe_member_config(config) -> dict[str, Any] | None:
    """Return the durable/public part of the shared Member configuration.

    API credentials are process/deployment secrets.  A run snapshot is both
    persisted and returned by the run API, so storing the raw key there would
    make a normal status request a credential disclosure.  The live config is
    still used for model calls after a restart; the snapshot only records the
    shape and a non-reversible identity of the configured key.
    """
    if config is None:
        return None
    data = config.model_dump(mode="json")
    api_key = str(data.pop("api_key", "") or "")
    data["api_key_set"] = bool(api_key)
    if api_key:
        data["api_key_fingerprint"] = hashlib.sha256(api_key.encode()).hexdigest()[:16]
    return data

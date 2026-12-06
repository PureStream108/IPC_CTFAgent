from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

from backend.memory.memory_store import CATEGORIES, MemoryStore

_logger = logging.getLogger(__name__)

SEED_FILENAME = "seed_memories.json"
SEED_ID_PREFIX = "seed_"
SEED_SOURCE = "builtin"
DISABLE_ENV = "IPC_MEMORY_SEED"
MAX_CONTENT_CHARS = 1200

# The seed set is written from third-party benchmark experience and must not
# carry the benchmark's identity or any challenge-specific material into the
# store, because every downstream agent reads it as neutral prior knowledge.
FORBIDDEN_MARKERS = (
    "xbow",
    "tsecbench",
    "tsec bench",
    "tse cbench",
    "ipc_ctfagent",
    "ipc-ctfagent",
    "ipc-agent",
    "purestream",
    "bctf",
    "lcg",
    "榜单",
    "评测集",
    "writeup",
)


def seed_path() -> Path:
    return Path(__file__).with_name(SEED_FILENAME)


def _disabled() -> bool:
    value = os.environ.get(DISABLE_ENV, "").strip().lower()
    return value in {"0", "false", "no", "off"}


def _check_markers(identifier: str, text: str) -> None:
    lowered = text.lower()
    hit = [marker for marker in FORBIDDEN_MARKERS if marker in lowered]
    if hit:
        raise ValueError(f"seed entry {identifier} leaks benchmark markers: {hit}")


def load_seed_entries(path: str | Path | None = None) -> list[dict[str, Any]]:
    """Read and validate the built-in method library.

    Validation is strict on purpose: a malformed or de-identification-breaking
    entry should fail the deployment loudly instead of quietly polluting every
    later agent's prior knowledge.
    """

    target = Path(path) if path is not None else seed_path()
    payload = json.loads(target.read_text(encoding="utf-8"))
    raw = payload.get("entries") if isinstance(payload, dict) else payload
    if not isinstance(raw, list):
        raise ValueError(f"{target.name} must contain a list of entries")

    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"seed entry #{index} is not an object")
        identifier = str(item.get("id") or "")
        if not identifier.startswith(SEED_ID_PREFIX):
            raise ValueError(f"seed entry #{index} must use the {SEED_ID_PREFIX} id prefix")
        if identifier in seen:
            raise ValueError(f"duplicate seed id {identifier}")
        seen.add(identifier)
        category = str(item.get("category") or "")
        if category not in CATEGORIES:
            raise ValueError(f"seed entry {identifier} has unknown category {category!r}")
        title = str(item.get("title") or "").strip()
        content = str(item.get("content") or "").strip()
        if not title or not content:
            raise ValueError(f"seed entry {identifier} needs a title and content")
        if len(content) > MAX_CONTENT_CHARS:
            raise ValueError(
                f"seed entry {identifier} is {len(content)} chars; keep a method to one paragraph "
                f"(<= {MAX_CONTENT_CHARS})"
            )
        _check_markers(identifier, f"{title}\n{content}")
        entries.append(
            {
                "id": identifier,
                "category": category,
                "title": title,
                "content": content,
                "tags": [str(tag) for tag in item.get("tags") or []],
            }
        )
    return entries


def seed_builtin_memories(
    store: MemoryStore,
    *,
    path: str | Path | None = None,
    force: bool = False,
    mirror: bool = True,
) -> int:
    """Load the built-in method library into the store, skipping existing rows."""

    if not force and _disabled():
        return 0
    try:
        entries = load_seed_entries(path)
    except FileNotFoundError:
        _logger.warning("memory seed file is missing; built-in library not installed")
        return 0
    if not entries:
        return 0
    if not force and store.count(SEED_SOURCE) >= len(entries):
        return 0
    return store.seed(entries, mirror=mirror)

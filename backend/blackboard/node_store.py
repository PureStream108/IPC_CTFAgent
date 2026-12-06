from __future__ import annotations

import re
from typing import Any

from backend.blackboard.ids import next_fact_id, utcnow
from backend.blackboard.models import Fact

_FINDING_RE = re.compile(
    r"(?P<path>[A-Za-z0-9_./-]+\.(?:c|cc|cpp|cxx|h|hpp|py|js|ts|java))"
    r"(?::|\s+lines?\s+)(?P<line>\d+(?:-\d+)?)"
    r".*?(?P<commit>\b[0-9a-f]{7,40}\b)",
    re.IGNORECASE | re.DOTALL,
)


def _finding_key(description: str) -> tuple[str, str, str] | None:
    match = _FINDING_RE.search(description)
    if match is None:
        return None
    return (
        match.group("path").replace("\\", "/").lower(),
        match.group("line"),
        match.group("commit").lower(),
    )


def _existing_equivalent_fact(conn: Any, project_id: str, description: str) -> Fact | None:
    normalized = " ".join(description.split())
    row = conn.execute(
        "SELECT id, description, created_at FROM facts "
        "WHERE project_id = %s AND description = %s ORDER BY created_at, id LIMIT 1",
        (project_id, normalized),
    ).fetchone()
    if row is not None:
        return Fact(id=row["id"], description=row["description"], created_at=row["created_at"])

    key = _finding_key(normalized)
    if key is None:
        return None
    rows = conn.execute(
        "SELECT id, description, created_at FROM facts WHERE project_id = %s ORDER BY created_at, id",
        (project_id,),
    ).fetchall()
    for row in rows:
        if _finding_key(row["description"]) == key:
            return Fact(id=row["id"], description=row["description"], created_at=row["created_at"])
    return None


def insert_fact(conn: Any, project_id: str, fact_id: str, description: str) -> Fact:
    now = utcnow()
    conn.execute(
        "INSERT INTO facts (id, project_id, description, created_at) VALUES (%s, %s, %s, %s)",
        (fact_id, project_id, description, now),
    )
    return Fact(id=fact_id, description=description, created_at=now)


def reserve_fact(conn: Any, project_id: str, description: str) -> Fact:
    """Allocate a fact id before a caller performs its fenced edge update."""

    return Fact(
        id=next_fact_id(conn, project_id),
        description=description,
        created_at=utcnow(),
    )


def create_fact(conn: Any, project_id: str, description: str) -> Fact:
    description = " ".join(description.split())
    existing = _existing_equivalent_fact(conn, project_id, description)
    if existing is not None:
        return existing
    fid = next_fact_id(conn, project_id)
    return insert_fact(conn, project_id, fid, description)


def list_facts(conn: Any, project_id: str) -> list[Fact]:
    rows = conn.execute(
        "SELECT id, description, created_at FROM facts WHERE project_id = %s ORDER BY created_at, id",
        (project_id,),
    ).fetchall()
    return [Fact(id=r["id"], description=r["description"], created_at=r["created_at"]) for r in rows]


def fact_exists(conn: Any, project_id: str, fact_id: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM facts WHERE id = %s AND project_id = %s", (fact_id, project_id)
    ).fetchone()
    return row is not None

def fact_snapshot(conn: Any, project_id: str, limit: int) -> list[Fact]:
    """Return the facts worth injecting on dispatch, ordered by fact id.

    The snapshot is {origin, goal} plus the most recently written limit
    facts.  The renderer applies truncation and its own ordering, so only the
    columns the injection needs are read here.
    """
    limit = max(1, min(int(limit), 64))
    recent = conn.execute(
        "SELECT id, description FROM facts WHERE project_id = %s "
        "ORDER BY created_at DESC, id DESC LIMIT %s",
        (project_id, limit),
    ).fetchall()
    pinned = conn.execute(
        "SELECT id, description FROM facts "
        "WHERE project_id = %s AND id IN ('origin', 'goal')",
        (project_id,),
    ).fetchall()
    merged: dict[str, Fact] = {}
    for row in [*pinned, *recent]:
        merged.setdefault(row["id"], Fact(id=row["id"], description=row["description"]))
    return [merged[fact_id] for fact_id in sorted(merged)]

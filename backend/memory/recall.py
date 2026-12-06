"""Bounded, evidence-driven method recall shared by every scheduler."""

from __future__ import annotations

import hashlib
import json
import re

from backend.core.memory_writer import generalize
from backend.memory.memory_search import _query_terms, score_memory
from backend.memory.memory_seed import FORBIDDEN_MARKERS
from backend.memory.memory_store import MemoryStore

_BROAD = {
    "web",
    "pentest",
    "misc",
    "ctf",
    "knowledge",
    "lessons",
    "solution",
    "the",
    "and",
    "with",
    "from",
}
_UNSAFE = re.compile(
    r"(?<!\w)(?:[/\\][\w.$-]+)|(?:payload|curl\s|wget\s)|[<>{}`]|\b(?:\d{1,4}:){2}",
    re.I,
)
_ALIASES = (
    (
        ("jinja", "templateerror", "undefinederror", "ssti", "模板"),
        ("ssti", "template", "模板"),
    ),
    (("sql", "sqlite", "mysql", "注入"), ("sql", "sqli", "注入")),
    (("traceback", "flask", "werkzeug"), ("python", "flask")),
    (("jwt", "session", "cookie", "会话"), ("jwt", "session", "会话")),
    (("deserialize", "pickle", "反序列化"), ("deserialization", "pickle", "反序列化")),
)


def safe_method(text: str) -> str:
    text = " ".join(str(text or "").split())
    if not text or any(x in text.lower() for x in FORBIDDEN_MARKERS):
        return ""
    if generalize(text) != text or _UNSAFE.search(text):
        return ""
    return text


def _signal_terms(text: str) -> set[str]:
    terms = set(_query_terms(text)) - _BROAD
    low = text.lower()
    for keys, values in _ALIASES:
        if any(key in low for key in keys):
            for value in values:
                terms.update(_query_terms(value))
    return terms


def recall_methods(
    challenge: dict,
    *,
    store=None,
    facts=(),
    attempts=(),
    limit=3,
    item_chars=120,
    style="method",
    connection=None,
) -> list[dict]:
    if store is None:
        return []
    metadata = challenge.get("metadata") or {}
    pid = challenge.get("project_id") or challenge.get("id")
    observations = [
        f
        for f in facts
        if (f.get("id") if isinstance(f, dict) else getattr(f, "id", None))
        not in {"origin", "goal"}
    ]
    fact_text = " ".join(
        str(
            f.get("description", "")
            if isinstance(f, dict)
            else getattr(f, "description", f)
        )[:600]
        for f in observations[-24:]
    )
    failed_text = " ".join(
        str(
            a.get("description", "")
            if isinstance(a, dict)
            else getattr(a, "description", a)
        )[:300]
        for a in list(attempts)[-12:]
    )
    primary = _signal_terms(fact_text)
    failed = _signal_terms(failed_text)
    background = _signal_terms(
        " ".join(
            str(metadata.get(k) or challenge.get(k) or "")[:1500]
            for k in ("title", "category", "description")
        )
    )
    # Once observations exist, a generic challenge title cannot override them.
    required = primary or failed or background
    if not required:
        return []
    ranked = []
    candidates = (
        store.list(None, connection=connection)
        if isinstance(store, MemoryStore) and connection is not None
        else store.list(None)
    )
    for memory in candidates:
        if pid and getattr(memory, "project_id", None) == pid:
            continue
        title, method = safe_method(memory.title), safe_method(memory.content)
        if not title or not method:
            continue
        terms = set(_query_terms(" ".join([title, method, *memory.tags]))) - _BROAD
        matched = sorted(required & terms, key=lambda s: (-len(s), s))
        if not matched:
            continue
        score = (
            2.5 * score_memory(memory, sorted(primary))
            + 1.5 * score_memory(memory, sorted(failed))
            + score_memory(memory, sorted(background))
        )
        if score <= 0:
            continue
        if style == "tactic":
            ranked.append(
                (
                    score,
                    str(getattr(memory, "id", title)),
                    {"tactic": title[:item_chars]},
                    method.casefold(),
                )
            )
            continue
        premise = "、".join(s for s in matched[:4] if safe_method(s))[:100]
        method_match = re.search(r"(?:方法|method)\s*[:：]\s*(.+)", method, re.I)
        short_method = method_match.group(1) if method_match else method
        result = {
            "tactic": title[:120],
            "memory_id": str(getattr(memory, "id", title)),
            "method": short_method[:item_chars],
            "preconditions": premise,
            "reason": (
                "当前事实匹配："
                if primary
                else "失败方向匹配："
                if failed
                else "任务描述匹配："
            )
            + premise,
            "source": str(getattr(memory, "source", "legacy")),
            "source_project_id": getattr(memory, "project_id", None),
            "score": round(score, 3),
        }
        result["direction"] = format_method(result)
        ranked.append((score, result["memory_id"], result, method.casefold()))
    ranked.sort(key=lambda x: (-x[0], x[1]))
    picked, seen = [], set()
    for _, _, result, body in ranked:
        if body in seen:
            continue
        seen.add(body)
        picked.append(result)
        if len(picked) >= max(1, min(8, limit)):
            break
    return picked


def format_method(item: dict) -> str:
    if "method" not in item:
        return item["tactic"]
    return (
        f"历史方法（须当场验证）：{item['tactic']}；前提：{item['preconditions']}；"
        f"方法：{item['method']}；{item['reason']}；来源：{item['memory_id']}（{item.get('source', 'legacy')}）"
    )


def recall_signature(items: list[dict]) -> str:
    return hashlib.sha256(
        json.dumps(items, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()[:20]


def recall_for_project(connection, project_id: str, store, runtime) -> list[dict]:
    if getattr(runtime, "memory_inject_mode", "scheduler") == "off":
        return []
    project = connection.execute(
        "SELECT * FROM projects WHERE id=%s", (project_id,)
    ).fetchone()
    if not project:
        return []
    origin = connection.execute(
        "SELECT description FROM facts WHERE project_id=%s AND id='origin'",
        (project_id,),
    ).fetchone()
    project = {**project, "description": (origin or {}).get("description", "")}
    facts = connection.execute(
        "SELECT id,description FROM facts WHERE project_id=%s ORDER BY created_at DESC,id DESC LIMIT 24",
        (project_id,),
    ).fetchall()[::-1]
    # A concluded attempt and its report are useful negative query context, not a prohibition.
    attempts = connection.execute(
        "SELECT description FROM intents WHERE project_id=%s AND concluded_at IS NOT NULL AND to_fact_id IS NULL ORDER BY created_at DESC LIMIT 12",
        (project_id,),
    ).fetchall()
    if project.get("category") == "pentest":
        board = connection.execute(
            """SELECT id,state,data FROM pentest_records WHERE project_id=%s
               AND kind IN ('asset','evidence','finding','coverage','blocked')
               ORDER BY updated_at DESC,id DESC LIMIT 16""",
            (project_id,),
        ).fetchall()[::-1]
        for record in board:
            data = record["data"]
            text = " ".join(
                str(data.get(k) or "")
                for k in (
                    "summary",
                    "description",
                    "vulnerability",
                    "source",
                    "test",
                    "reason",
                    "detail",
                )
            )[:600]
            if not text.strip():
                continue
            signal = {"id": "board:" + record["id"], "description": text}
            if record["state"] in {"failed", "rejected", "not_applicable"}:
                attempts.append(signal)
            else:
                facts.append(signal)
    reports = connection.execute(
        "SELECT progress,steps_json FROM reports WHERE project_id=%s ORDER BY created_at DESC LIMIT 8",
        (project_id,),
    ).fetchall()
    for report in reports:
        negative = " ".join(
            [
                str(report.get("progress") or ""),
                *[str(x) for x in (report.get("steps_json") or [])[-6:]],
            ]
        )[:1800]
        if re.search(
            r"失败|否证|排除|未复现|不成立|failed|disprov|rejected|no result",
            negative,
            re.I,
        ):
            attempts.append({"description": negative})
    return recall_methods(
        {"project_id": project_id, "metadata": project},
        store=store,
        facts=facts,
        attempts=attempts,
        limit=getattr(runtime, "memory_recall_limit", 3),
        item_chars=getattr(runtime, "memory_recall_item_chars", 120),
        style=getattr(runtime, "memory_recall_style", "method"),
        connection=connection,
    )

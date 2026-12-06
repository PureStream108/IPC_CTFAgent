"""Bounded rendering of durable decisions, not executable instructions."""

from __future__ import annotations

from backend.members.facts import preview_text

HEADER = "## 已给过的方案（不是步骤清单；写下一份须对照全部，不只看最近一份）"
OUTCOMES = {
    "pending": "等待执行反馈",
    "oracle": "产生了新事实/新结论",
    "executed": "执行了，但没有新事实/新结论",
    "ignored": "未执行约束或重复被禁路径",
    "empty": "会话未跑起来",
}


def ledger_version(plans: list[dict]) -> tuple:
    # seq alone misses tightening and adjudication of an existing plan.
    return tuple(
        (p["seq"], p["outcome"], p.get("misses", 0), str(p.get("retired_at")))
        for p in plans
    )


def render_ledger(
    plans: list[dict], *, max_items: int = 8, budget_chars: int = 800
) -> str:
    if not plans or budget_chars <= len(HEADER) + 2:
        return ""
    selected = sorted(plans, key=lambda p: p["seq"])[-min(8, max(1, max_items)) :]
    lines = []
    for p in selected:
        tight = (
            f"【约束收紧 · 第 {p['misses']} 次】"
            if p.get("misses") and not p.get("retired_at")
            else ""
        )
        directions = (
            "；".join(p.get("directions") or []) or p.get("diagnosis") or "无新方向"
        )
        bans = (
            "；禁止重复：" + "；".join(p["ban_repeats"]) if p.get("ban_repeats") else ""
        )
        lines.append(
            f"- #{p['seq']} [{p['outcome']}] {tight}方向：{directions} ｜ 结果：{OUTCOMES[p['outcome']]}{bans}"
        )
    while len(lines) > 1 and len(HEADER + "\n" + "\n".join(lines)) > budget_chars:
        lines.pop(0)  # retain newest decisions
    room = budget_chars - len(HEADER) - 1
    text, _ = (
        preview_text(lines[0], room) if len(lines) == 1 else ("\n".join(lines), False)
    )
    return HEADER + "\n" + text

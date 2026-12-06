"""Deterministic, budgeted rendering for dispatch-time fact injection.

The framework *pushes* facts to a member; members have no read-only facts
query tool (plan VI, section 2.4).  This module owns the pure part of that
path:

* classify() - split facts into the normal segment and the separate
  park-handoff segment;
* render_snapshot() - the first dispatch of an attempt: a bounded snapshot
  (default 2000 chars / 120 chars per item) that always keeps the pinned
  origin / goal facts and renders in fact-id order;
* render_delta() - facts that arrived mid-session: one trailing "[facts] ..."
  block bounded by facts_delta_max_chars;
* preview_text() - the one truncation primitive both renderers share.

Nothing here touches the database, the sandbox or the logger, so the render
result is byte-identical for identical input - which is what keeps the
provider's prompt prefix cacheable across re-dispatches.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping

# Fact ids that carry the challenge statement / operator goal.  They are
# pinned: never truncated and never dropped for budget reasons.
ORIGIN_FACT_ID = "origin"
GOAL_FACT_ID = "goal"
PINNED_FACT_IDS = frozenset({ORIGIN_FACT_ID, GOAL_FACT_ID})

# Facts written by a parked attempt are rendered in their own segment so a
# long digest cannot crowd out the ordinary facts.
PARK_HANDOFF_PREFIX = "【park 交接"

# Defaults mirror RuntimeConfig; the member passes configured values in.
DEFAULT_FACTS_INJECT_BUDGET_CHARS = 2000
DEFAULT_FACTS_INJECT_MAX_ITEMS = 12
DEFAULT_FACTS_INJECT_ITEM_CHARS = 120
DEFAULT_FACTS_DELTA_MAX_CHARS = 300
DEFAULT_HANDOFF_BUDGET_CHARS = 600

# The member keeps the undelivered queue bounded; the queue only ever holds
# facts that have not been injected yet.
PENDING_QUEUE_LIMIT = 50

FACTS_DELTA_PREFIX = "[facts] "
NO_NEW_FACTS_TEXT = "no new facts since the previous attempt"

SNAPSHOT_SEPARATOR = "\n"
DELTA_SEPARATOR = " ; "
ELLIPSIS = "…"


@dataclass(frozen=True)
class FactEntry:
    """One normalized fact ready for rendering."""

    id: str
    description: str

    @property
    def pinned(self) -> bool:
        """True for the origin/goal facts: never truncated, never dropped."""
        return self.id in PINNED_FACT_IDS

    @property
    def handoff(self) -> bool:
        """True for park-handoff digests, which render in their own segment."""
        return self.description.startswith(PARK_HANDOFF_PREFIX)


@dataclass(frozen=True)
class FactSnapshot:
    """Rendered first-dispatch snapshot.

    facts / handoff are the two context segments; chars counts only the
    facts segment (the 2000-char acceptance budget), while handoff_chars
    counts the separately budgeted handoff segment.
    """

    facts: str
    handoff: str
    ids: tuple[str, ...]
    handoff_ids: tuple[str, ...]
    truncated: int
    dropped: int

    @property
    def chars(self) -> int:
        return len(self.facts)

    @property
    def handoff_chars(self) -> int:
        return len(self.handoff)

    @property
    def count(self) -> int:
        return len(self.ids) + len(self.handoff_ids)

    def event_payload(self) -> dict[str, int]:
        """Payload shared by the facts.injected log/run-event records."""
        return {
            "count": self.count,
            "chars": self.chars,
            "truncated": self.truncated,
            "dropped": self.dropped,
        }


@dataclass(frozen=True)
class FactDelta:
    """Rendered mid-session delta: a single trailing "[facts] ..." block."""

    text: str
    ids: tuple[str, ...]
    truncated: int
    deferred: int

    @property
    def chars(self) -> int:
        return len(self.text)

    def event_payload(self) -> dict[str, int]:
        """Payload shared by the facts.injected log/run-event records."""
        return {
            "count": len(self.ids),
            "chars": self.chars,
            "truncated": self.truncated,
            "dropped": self.deferred,
        }


def _text_of(raw: Any, key: str) -> str:
    """Read key from a dict/object/mapping without assuming the shape."""
    if isinstance(raw, Mapping):
        value = raw.get(key)
    else:
        value = getattr(raw, key, None)
    return value if isinstance(value, str) else ("" if value is None else str(value))


def normalize_entry(raw: Any) -> FactEntry | None:
    """Return a trimmed FactEntry or None for unusable input."""
    fact_id = _text_of(raw, "id").strip()
    description = _text_of(raw, "description").strip()
    if not fact_id or not description:
        return None
    return FactEntry(id=fact_id, description=description)


def normalize_entries(entries: Iterable[Any] | None) -> list[FactEntry]:
    """Normalize and de-duplicate by fact id, keeping the first occurrence."""
    seen: set[str] = set()
    result: list[FactEntry] = []
    for raw in entries or ():
        entry = normalize_entry(raw)
        if entry is None or entry.id in seen:
            continue
        seen.add(entry.id)
        result.append(entry)
    return result


def classify(entries: Iterable[Any] | None) -> tuple[list[FactEntry], list[FactEntry]]:
    """Split normalized entries into (facts, handoffs).

    entries is expected in write order (oldest first), which is how both the
    blackboard query and the member's pending queue order them.
    """
    normalized = normalize_entries(entries)
    facts = [entry for entry in normalized if not entry.handoff]
    handoffs = [entry for entry in normalized if entry.handoff]
    return facts, handoffs


def select_new_entries(
    entries: Iterable[Any] | None, injected_ids: Iterable[str] | None = None,
) -> list[FactEntry]:
    """Return the entries whose id was not injected yet, preserving order."""
    injected = {str(fact_id) for fact_id in (injected_ids or ())}
    return [entry for entry in normalize_entries(entries) if entry.id not in injected]


def preview_text(text: str, limit: int) -> tuple[str, bool]:
    """Collapse whitespace and cut to limit characters.

    Returns (text, truncated).  The returned string is never longer than
    limit (an ellipsis is included in the budget) so callers can sum lengths
    to enforce a hard budget.
    """
    collapsed = " ".join(str(text).split())
    if limit <= 0:
        return "", bool(collapsed)
    if len(collapsed) <= limit:
        return collapsed, False
    if limit == 1:
        return ELLIPSIS, True
    return collapsed[: limit - 1].rstrip() + ELLIPSIS, True


def _truncate_plain(text: str, limit: int) -> tuple[str, bool]:
    """Cut raw text (newlines kept) to limit characters."""
    if limit <= 0:
        return "", bool(text)
    if len(text) <= limit:
        return text, False
    if limit == 1:
        return ELLIPSIS, True
    return text[: limit - 1].rstrip() + ELLIPSIS, True


def _line(fact_id: str, text: str) -> str:
    return f"{fact_id}: {text}"


def _joined_length(lines: list[str]) -> int:
    return len(SNAPSHOT_SEPARATOR.join(lines))


def _render_fact_lines(rendered: dict[str, str], order: list[str]) -> list[str]:
    return [_line(fact_id, rendered[fact_id]) for fact_id in order]


def render_snapshot(
    entries: Iterable[Any] | None,
    *,
    injected_ids: Iterable[str] | None = None,
    budget_chars: int = DEFAULT_FACTS_INJECT_BUDGET_CHARS,
    max_items: int = DEFAULT_FACTS_INJECT_MAX_ITEMS,
    item_chars: int = DEFAULT_FACTS_INJECT_ITEM_CHARS,
    handoff_budget_chars: int = DEFAULT_HANDOFF_BUDGET_CHARS,
) -> FactSnapshot:
    """Render the first-dispatch snapshot.

    Candidate set: {origin, goal} plus the most recent max_items ordinary
    facts (entries is oldest-first).  Entries already listed in injected_ids
    are skipped so a re-dispatch only carries new facts.  Everything renders
    in fact-id order; on budget overflow the oldest non-pinned fact is
    dropped first.  origin / goal are never truncated and never dropped, even
    when they alone exceed the budget.
    """
    fresh = select_new_entries(entries, injected_ids)
    fact_entries, handoff_entries = classify(fresh)
    pinned = [entry for entry in fact_entries if entry.pinned]
    ordinary = [entry for entry in fact_entries if not entry.pinned]
    recent = ordinary[-max(1, int(max_items)):]
    selected = pinned + recent

    # Truncate first, then decide what the budget can hold; keeping this in
    # two passes is what makes the output deterministic.
    rendered: dict[str, str] = {}
    was_truncated: dict[str, bool] = {}
    for entry in selected:
        if entry.pinned:
            text, cut = entry.description, False
        else:
            text, cut = preview_text(entry.description, int(item_chars))
        rendered[entry.id] = text
        was_truncated[entry.id] = cut

    # Budget overflow drops the oldest non-pinned fact first (write order) and
    # never a pinned one - even when the pinned facts alone exceed the budget.
    drop_order = [entry.id for entry in recent]
    dropped = 0
    while _joined_length(_render_fact_lines(rendered, sorted(rendered))) > budget_chars:
        victim = next((fact_id for fact_id in drop_order if fact_id in rendered), None)
        if victim is None:
            break  # only pinned facts remain: they are never dropped
        rendered.pop(victim, None)
        was_truncated.pop(victim, None)
        dropped += 1

    order = sorted(rendered)
    lines = _render_fact_lines(rendered, order)
    truncated = sum(1 for fact_id in order if was_truncated.get(fact_id))
    facts_text = SNAPSHOT_SEPARATOR.join(lines)
    handoff_text, handoff_ids, handoff_truncated, handoff_dropped = _render_handoff(
        handoff_entries, int(handoff_budget_chars)
    )
    return FactSnapshot(
        facts=facts_text,
        handoff=handoff_text,
        ids=tuple(order),
        handoff_ids=handoff_ids,
        truncated=truncated + handoff_truncated,
        dropped=dropped + handoff_dropped,
    )


def _render_handoff(
    entries: list[FactEntry], budget_chars: int,
) -> tuple[str, tuple[str, ...], int, int]:
    """Render park-handoff digests within their own budget.

    The newest handoff is kept first and only cut (with an ellipsis) when it
    alone does not fit; older digests are dropped before the newest is cut.
    """
    if not entries:
        return "", (), 0, 0
    budget = max(0, int(budget_chars))
    ranked = list(reversed(entries))  # newest first: write order is oldest-first
    included: list[FactEntry] = []
    included_text: dict[str, str] = {}
    used = 0
    truncated = 0
    dropped = 0
    for entry in ranked:
        line = _line(entry.id, entry.description)
        separator = len(SNAPSHOT_SEPARATOR) if included else 0
        if used + separator + len(line) <= budget:
            included.append(entry)
            included_text[entry.id] = entry.description
            used += separator + len(line)
            continue
        if not included:
            room = budget - len(entry.id) - 2
            if room > 1:
                text, _ = _truncate_plain(entry.description, room)
                included.append(entry)
                included_text[entry.id] = text
                truncated += 1
            dropped = len(ranked) - len(included)
            break
        dropped = len(ranked) - len(included)
        break
    included.sort(key=lambda entry: entry.id)
    text = SNAPSHOT_SEPARATOR.join(
        _line(entry.id, included_text[entry.id]) for entry in included
    )
    return text, tuple(entry.id for entry in included), truncated, dropped


def render_delta(
    entries: Iterable[Any] | None,
    *,
    injected_ids: Iterable[str] | None = None,
    max_chars: int = DEFAULT_FACTS_DELTA_MAX_CHARS,
    item_chars: int = DEFAULT_FACTS_INJECT_ITEM_CHARS,
) -> FactDelta:
    """Render pending facts as one trailing "[facts] ..." message.

    Entries render in fact-id order and are added greedily until max_chars is
    reached; the ones that did not fit stay pending (deferred) instead of
    being dropped.  When even the first entry does not fit, it is cut to size
    so the queue always makes progress.
    """
    fresh = sorted(select_new_entries(entries, injected_ids), key=lambda entry: entry.id)
    budget = max(0, int(max_chars))
    prefix = FACTS_DELTA_PREFIX
    if not fresh:
        return FactDelta(text="", ids=(), truncated=0, deferred=0)
    if len(prefix) >= budget:
        return FactDelta(text="", ids=(), truncated=0, deferred=len(fresh))

    room = budget - len(prefix)
    parts: list[str] = []
    ids: list[str] = []
    truncated = 0
    deferred = 0
    for entry in fresh:
        text, cut = preview_text(entry.description, int(item_chars))
        line = _line(entry.id, text)
        separator = len(DELTA_SEPARATOR) if parts else 0
        if separator + len(line) <= room:
            parts.append(line)
            ids.append(entry.id)
            truncated += int(cut)
            room -= separator + len(line)
            continue
        if not parts:
            available = room - len(entry.id) - 2
            if available > 1:
                cut_text, _ = _truncate_plain(entry.description, available)
                line = _line(entry.id, cut_text)
                parts.append(line)
                ids.append(entry.id)
                truncated += 1
                room = max(0, room - len(line))
            else:
                deferred += 1
            continue
        deferred += 1
    text = prefix + DELTA_SEPARATOR.join(parts) if parts else ""
    return FactDelta(text=text, ids=tuple(ids), truncated=truncated, deferred=deferred)

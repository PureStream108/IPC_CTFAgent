from __future__ import annotations

from backend.memory.memory_store import Memory, MemoryStore, _is_cjk, _tokenize

PREVIEW_CHARS = 160


def preview(content: str, limit: int = PREVIEW_CHARS) -> str:
    """One-line teaser of a memory body, whitespace folded for a compact list."""

    flattened = " ".join(str(content or "").split())
    if len(flattened) <= limit:
        return flattened
    return flattened[: limit - 1].rstrip() + "…"


def _query_terms(query: str) -> list[str]:
    # A one-character CJK term is meaningful; a one-character latin term is noise.
    return [t for t in _tokenize(query.lower()) if len(t) >= 2 or _is_cjk(t)]


def score_memory(mem: Memory, terms: list[str]) -> float:
    if not terms:
        return 0.0
    title_terms = set(_tokenize(mem.title.lower()))
    tag_terms = {t.lower() for t in mem.tags}
    body_terms = set(_tokenize(mem.content.lower()))
    score = 0.0
    for term in terms:
        if term in title_terms:
            score += 3.0
        if term in tag_terms:
            score += 2.5
        if term in body_terms:
            score += 1.0
    return score


def search(
    store: MemoryStore,
    query: str,
    category: str | None = None,
    limit: int = 5,
) -> list[tuple[Memory, float]]:
    terms = _query_terms(query)
    candidates = store.list(category)
    scored = [(m, score_memory(m, terms)) for m in candidates]
    scored = [(m, s) for (m, s) in scored if s > 0]
    scored.sort(key=lambda pair: pair[1], reverse=True)
    # Collapse identical bodies: near-duplicate automatically distilled
    # memories used to fill the whole result window with the same template.
    results: list[tuple[Memory, float]] = []
    seen: set[str] = set()
    for mem, score in scored:
        key = " ".join(mem.content.split()).lower()
        if key in seen:
            continue
        seen.add(key)
        results.append((mem, score))
        if len(results) >= limit:
            break
    return results

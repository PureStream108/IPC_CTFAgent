"""Compatibility entry point for shared scheduler method recall."""
from backend.memory.recall import recall_methods


def recall_for_challenge(challenge, *, store=None, limit=3, item_chars=120, facts=(), attempts=(), style="tactic"):
    return recall_methods(challenge, store=store, limit=limit, item_chars=item_chars,
                          facts=facts, attempts=attempts, style=style)

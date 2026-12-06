from types import SimpleNamespace

from backend.members.base_member import BaseMember
from backend.members.plan_ledger import HEADER, ledger_version, render_ledger


def plan(seq=1, **kw):
    return {
        "seq": seq,
        "outcome": "executed",
        "misses": 0,
        "retired_at": None,
        "directions": ["compare independent evidence"],
        **kw,
    }


def test_bounded_newest_eight_and_no_empty_block():
    assert render_ledger([]) == ""
    text = render_ledger([plan(n) for n in range(1, 20)], budget_chars=800)
    assert text.startswith(HEADER) and len(text) <= 800
    assert "#19 " in text and "#1 " not in text
    assert text.count("- #") <= 8
    text = render_ledger([plan(directions=["x" * 4000])], budget_chars=80)
    assert len(text) <= 80


def test_same_seq_tightening_changes_version():
    before = plan(outcome="ignored", misses=1)
    after = plan(outcome="ignored", misses=2)
    assert ledger_version([before]) != ledger_version([after])
    assert "【约束收紧 · 第 2 次】" in render_ledger([after])


def test_member_injects_once_then_reinjects_tightening():
    plans = [plan()]
    member = object.__new__(BaseMember)
    member._plans_injected_version = ()
    member._plans_injected_seq = 0
    member.deps = SimpleNamespace(
        competition_assignment={"challenge_id": "c"},
        runtime=None,
        competition_store=SimpleNamespace(recent_plans=lambda *a, **kw: plans),
    )
    assert member._plan_ledger_context()
    assert member._plan_ledger_context() == ""
    plans[0] = plan(outcome="ignored", misses=1)
    assert "约束收紧" in member._plan_ledger_context()
    assert member._plan_ledger_context() == ""

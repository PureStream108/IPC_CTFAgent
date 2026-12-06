from types import SimpleNamespace

import pytest

from backend.competition.recall import recall_for_challenge
from backend.memory.memory_seed import load_seed_entries
from backend.members.member_tools import tools_for_category


@pytest.mark.parametrize("category", ["web", "crypto", "pentest"])
def test_member_tools_never_advertise_memory(category):
    names = {tool["name"] for tool in tools_for_category(category)}
    assert not names.intersection({"memory_search", "memory_get"})


def test_recall_only_whitelisted_names_not_bodies():
    title = load_seed_entries()[0]["title"]
    mem = SimpleNamespace(
        title=title,
        category="knowledge",
        tags=["sql"],
        content="Compare independent observable signals.",
    )
    store = SimpleNamespace(list=lambda category: [mem])
    result = recall_for_challenge(
        {"metadata": {"title": "SQL", "category": "web"}}, store=store
    )
    assert result == [{"tactic": title}]
    assert "Compare" not in str(result)


@pytest.mark.parametrize(
    "body",
    [
        "Contact 192.0.2.1",
        "Read /flag",
        "Inspect /etc/passwd",
        "payload: secret",
        "curl https://example.test",
        "flag{secret}",
        "xbow benchmark",
        "C:\\temp\\secret",
    ],
)
def test_recall_rejects_identity_paths_payloads(body):
    title = load_seed_entries()[0]["title"]
    mem = SimpleNamespace(title=title, category="knowledge", tags=["sql"], content=body)
    assert (
        recall_for_challenge(
            {"metadata": {"title": "SQL"}}, store=SimpleNamespace(list=lambda _: [mem])
        )
        == []
    )


def test_off_disables_scheduler_recall():
    from backend.competition.service import CompetitionService

    service = object.__new__(CompetitionService)
    service.state = SimpleNamespace(
        config=SimpleNamespace(runtime=SimpleNamespace(memory_inject_mode="off"))
    )
    assert service._recall_tactics({"metadata": {"title": "SQL"}}) == []

import pytest

from backend.competition.plans import plan_outcome, repeated_bindings


@pytest.mark.parametrize(
    "plan,turn,after,outcome",
    [
        ({}, {"steps": 0}, {"facts": 1}, "oracle"),
        ({"must_intents": ["i1"]}, {"steps": 0, "graph_actions": True}, {}, "oracle"),
        ({"must_intents": ["i1"]}, {"steps": 0}, {}, "ignored"),
        (
            {"must_intents": ["i1"]},
            {"steps": 2, "claimed_intents": ["i1"]},
            {},
            "executed",
        ),
        (
            {"ban_repeats": ["/admin"]},
            {"steps": 2, "repeated_paths": ["/admin"]},
            {},
            "ignored",
        ),
        (
            {"ban_repeats": ["/admin"]},
            {"steps": 2, "repeated_paths": ["/other"]},
            {},
            "executed",
        ),
        ({}, {"steps": 0}, {}, "empty"),
        ({}, {"steps": 10}, {}, "executed"),
    ],
)
def test_outcome_priority(plan, turn, after, outcome):
    assert plan_outcome(plan, {}, after, turn) == outcome


def test_ban_matches_exact_command_or_url_path():
    assert repeated_bindings(
        "bash", {"command": "curl https://host/admin?x=1"}, ["/admin"]
    ) == ["/admin"]
    assert not repeated_bindings(
        "bash", {"command": "curl https://host/admin-v2"}, ["/admin"]
    )
    assert repeated_bindings("job_start", {"command": "make all"}, ["make all"]) == [
        "make all"
    ]
    assert not repeated_bindings("job_start", {"command": "make clean"}, ["make all"])
    assert not repeated_bindings("report", {"progress": "make all"}, ["make all"])
    assert repeated_bindings("tool", {"server": "web", "tool": "fetch", "args": {"urls": ["https://host/admin"]}}, ["/admin"]) == ["/admin"]

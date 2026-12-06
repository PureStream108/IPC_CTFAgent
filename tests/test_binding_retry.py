import pytest

from backend.blackboard import graph_store
from tests.test_graph_idle_service import finish, planning as planning_fixture

planning = planning_fixture

pytestmark = pytest.mark.postgres


def test_three_ignored_retries_same_plan_then_retire(planning):
    service, run, challenge, seat, iid = planning
    plan = service.store.append_plan(
        run["id"],
        challenge["id"],
        source="human",
        member=seat["member"],
        directions=["validate"],
        must_intents=[iid],
        ban_repeats=["/admin"],
    )
    for n in range(1, 4):
        finish(service, run, seat, iid, n, claimed=False)
        current = service.store.recent_plans(challenge["id"])[0]
        assert current["id"] == plan["id"] and current["misses"] == n
        if n < 3:
            assert current["retired_at"] is None
            replacement = service.store.append_plan(
                run["id"],
                challenge["id"],
                source="member",
                member=seat["member"],
                directions=["replacement"],
            )
            assert replacement["id"] == plan["id"]
        else:
            assert current["retired_at"] is not None
    assert service.store.plan_metrics(run["id"])["binding_tightened"] == 2
    assert service.store.plan_metrics(run["id"])["binding_retired"] == 1
    new = service.store.append_plan(
        run["id"],
        challenge["id"],
        source="member",
        member=seat["member"],
        directions=["replacement"],
    )
    assert new["seq"] == plan["seq"] + 1
    with service.state.db.connect() as conn:
        assert any(
            "禁止重复：/admin" in h.content
            for h in graph_store.list_hints(conn, challenge["project_id"])
        )


@pytest.mark.parametrize("steps,count,outcome", [(1, 5, "executed"), (0, 3, "empty")])
def test_execution_or_empty_never_accumulates_binding_misses(
    planning, steps, count, outcome
):
    service, run, challenge, seat, iid = planning
    service.store.append_plan(
        run["id"],
        challenge["id"],
        source="member",
        member=seat["member"],
        directions=["test"],
    )
    for n in range(count):
        finish(service, run, seat, iid, n, steps=steps)
    current = service.store.recent_plans(challenge["id"])[0]
    assert current["outcome"] == outcome and current["misses"] == 0
    assert service.store.challenges(run["id"])[0]["metadata"]["idle_plans"] == count
    if not steps:
        assert (
            service.store.plan_metrics(run["id"])["event_counts"][
                "challenge.plan_empty"
            ]
            == count
        )

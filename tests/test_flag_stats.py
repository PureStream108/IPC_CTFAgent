"""Post-verdict flag accounting, the rejection gate and the context notes.

These are the pieces ported from AtkBrain's post-rejection checks:
``flag_submission_stats`` (distinct verified/rejected values),
``claimed_secret_disproved`` (nothing verified while rejections pile up) and
the worker-facing "do NOT resubmit" list.
"""

from __future__ import annotations

import uuid

import pytest

from backend.blackboard import edge_store, graph_store
from backend.core.flag_stats import (
    FlagAccount,
    flag_account,
    flag_was_rejected,
    rejection_notes,
)
from backend.core.ipc import FlagAlreadyRejected, submit_flag_candidate
from backend.core.state import AppState
from tests.helpers import write_mock_config

pytestmark = pytest.mark.postgres


@pytest.fixture
def state(tmp_path):
    cfgdir = write_mock_config(tmp_path / "config")
    st = AppState(root=tmp_path, config_dir=cfgdir)
    st.pool.backend = "local"
    st.network.backend = "local"
    try:
        yield st
    finally:
        if st.orchestrator is not None:
            st.orchestrator.shutdown()
        st.close()


def _project(state, *, platform: str | None = None, external_id: str | None = None) -> str:
    with state.db.connect() as conn:
        pid = graph_store.create_project(
            conn,
            "Flag Demo",
            "https://platform.example/challenge",
            "capture the flag",
            "web",
            external_id=external_id,
            platform=platform,
        )
        graph_store.set_status(conn, pid, "running")
        edge_store.complete_goal_intent(conn, pid, ["origin"], "flag captured", "tester", "tester")
    return pid


def _record(state, pid: str, value: str, status: str) -> None:
    with state.db.connect() as conn:
        conn.execute(
            """
            INSERT INTO flag_submissions (
                project_id, candidate, normalized_flag, status, source,
                evidence_artifact, idempotency_key, created_at, verified_at
            ) VALUES (%s, %s, %s, %s, 'test', NULL, %s, now(), NULL)
            """,
            (pid, value, value, status, f"key:{uuid.uuid4().hex}"),
        )


def test_account_counts_distinct_verified_and_rejected(state):
    pid = _project(state)
    _record(state, pid, "flag{good}", "verified")
    _record(state, pid, "flag{wrong-a}", "rejected")
    _record(state, pid, "flag{wrong-a}", "rejected")
    _record(state, pid, "flag{wrong-b}", "rejected")
    _record(state, pid, "flag{pending}", "pending")

    account = flag_account(state.db, pid)

    assert (account.verified, account.rejected, account.pending) == (1, 2, 1)
    assert account.rejected_values == ("flag{wrong-a}", "flag{wrong-b}")


def test_a_verified_value_is_never_counted_as_rejected(state):
    pid = _project(state)
    _record(state, pid, "flag{same}", "rejected")
    _record(state, pid, "flag{same}", "verified")

    account = flag_account(state.db, pid)

    assert account.verified == 1
    assert account.rejected == 0
    assert account.disproves_claim() is False


def test_claim_is_disproved_only_after_two_rejections_without_a_success():
    assert FlagAccount(0, 1, 0, 0, (), ("a",)).disproves_claim() is False
    assert FlagAccount(0, 2, 0, 0, (), ("a", "b")).disproves_claim() is True
    assert FlagAccount(1, 5, 0, 0, ("ok",), ("a",)).disproves_claim() is False


def test_rejection_notes_carry_tally_list_and_disproof():
    account = FlagAccount(0, 2, 0, 0, (), ("flag{a}", "flag{b}"))

    notes = rejection_notes(account, legacy_values=["flag{legacy}"])
    joined = "\n".join(notes)

    assert "verified=0, rejected=2" in joined
    assert "flag{a}" in joined and "flag{b}" in joined and "flag{legacy}" in joined
    assert "do NOT resubmit" in joined
    assert "unverified" in joined


def test_flag_was_rejected_is_value_scoped(state):
    pid = _project(state)
    _record(state, pid, "flag{wrong}", "rejected")

    with state.db.connect() as conn:
        assert flag_was_rejected(conn, pid, "flag{wrong}") is True
        assert flag_was_rejected(conn, pid, "flag{other}") is False


def test_resubmitting_a_rejected_candidate_is_refused(state):
    pid = _project(state, platform="ret2shell", external_id="42")
    _record(state, pid, "flag{wrong}", "rejected")

    with state.db.connect() as conn:
        with pytest.raises(FlagAlreadyRejected):
            submit_flag_candidate(conn, pid, "flag{wrong}", source="test")


def test_a_different_candidate_is_still_queued_after_a_rejection(state):
    pid = _project(state, platform="ret2shell", external_id="42")
    _record(state, pid, "flag{wrong}", "rejected")

    with state.db.connect() as conn:
        result = submit_flag_candidate(conn, pid, "flag{next}", source="test")

    assert result["mode"] == "pending"

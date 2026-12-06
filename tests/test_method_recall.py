from types import SimpleNamespace

import pytest

from backend.core.config import RuntimeConfig
from backend.memory.memory_store import Memory
from backend.memory.recall import recall_methods, recall_for_project


def memory(identifier, title, content, tags, project_id=None):
    return Memory(
        id=identifier,
        category="knowledge",
        title=title,
        content=content,
        tags=tags,
        project_id=project_id,
        source="diamond",
        created_at="2026-11-16T00:00:00Z",
    )


SQL = memory(
    "learned-sql",
    "web：查询差异验证",
    "方法：比较查询条件与独立响应信号，先确认 SQL 解释差异。",
    ["sql", "sqli"],
    "previous-project",
)
TEMPLATE = memory(
    "learned-template",
    "web：模板异常归因",
    "方法：通过不同输入与异常变化确认模板解释位置。",
    ["ssti", "template", "python"],
)


def recall(items, facts=(), **kwargs):
    return recall_methods(
        {
            "project_id": "current",
            "metadata": {"title": "SQL assessment", "category": "web"},
        },
        store=SimpleNamespace(list=lambda _: items),
        facts=facts,
        **kwargs,
    )


def test_learned_non_seed_title_has_method_and_provenance():
    result = recall([SQL])[0]
    assert result["memory_id"] == "learned-sql"
    assert result["source_project_id"] == "previous-project"
    assert result["preconditions"] and result["reason"]
    assert "比较查询" in result["method"]
    assert "当场验证" in result["direction"]


def test_latest_observations_override_old_title_and_alias_error_features():
    result = recall(
        [SQL, TEMPLATE],
        [{"id": "f1", "description": "Jinja2 UndefinedError in python"}],
    )
    assert [r["memory_id"] for r in result] == ["learned-template"]
    assert "当前事实" in result[0]["reason"]


def test_short_method_prefers_method_paragraph_over_a_long_chain():
    item = SQL.model_copy(
        update={
            "content": "通用链条：" + "查询差异 → " * 40 + "方法：比较独立 SQL 响应。"
        }
    )
    result = recall([item], item_chars=20)[0]
    assert result["method"].startswith("比较独立 SQL 响应")


def test_failed_direction_can_supply_query_when_there_are_no_observations():
    result = recall(
        [TEMPLATE], attempts=[{"description": "已否证 Jinja2 模板猜测，需要独立验证"}]
    )
    assert result[0]["memory_id"] == "learned-template"
    assert "失败方向" in result[0]["reason"]


@pytest.mark.parametrize(
    "content", ["Contact 192.0.2.1", "read /flag", "payload: literal", "flag{secret}"]
)
def test_untransferable_memory_is_rejected(content):
    assert recall([SQL.model_copy(update={"content": content})]) == []


def test_self_echo_duplicate_bodies_budget_and_legacy_style():
    assert recall([SQL.model_copy(update={"project_id": "current"})]) == []
    result = recall([SQL, SQL.model_copy(update={"id": "duplicate"})], item_chars=20)
    assert len(result) == 1 and len(result[0]["method"]) <= 20
    assert recall([SQL], style="tactic") == [{"tactic": SQL.title}]


@pytest.mark.postgres
def test_pentest_board_evidence_changes_recall_without_publish_fact():
    from backend.blackboard import graph_store
    from backend.persistence.database import Database
    from backend.pentest import store as board

    db = Database().configure()
    try:
        with db.connect() as conn:
            pid = graph_store.create_project(
                conn, "Assessment", "SQL query", "Verify", "pentest"
            )
            store = SimpleNamespace(list=lambda _: [SQL, TEMPLATE])
            assert (
                recall_for_project(conn, pid, store, RuntimeConfig())[0]["memory_id"]
                == SQL.id
            )
            board.apply(
                conn,
                pid,
                "record_evidence",
                {
                    "path": "error.txt",
                    "summary": "Jinja2 UndefinedError traceback in python",
                },
                read_artifact=lambda _: b"error response",
            )
            assert (
                recall_for_project(conn, pid, store, RuntimeConfig())[0]["memory_id"]
                == TEMPLATE.id
            )
    finally:
        db.close()


@pytest.mark.postgres
def test_real_recall_does_not_acquire_a_second_pool_connection():
    from backend.blackboard import graph_store, node_store
    from backend.persistence.database import Database
    from backend.memory.memory_store import MemoryStore

    db = Database(min_size=1, max_size=1).configure()
    try:
        store = MemoryStore(db)
        store.add("knowledge", SQL.title, SQL.content, SQL.tags)
        with db.connect() as conn:
            pid = graph_store.create_project(
                conn, "Assessment", "SQL query", "Verify", "pentest"
            )
            node_store.create_fact(conn, pid, "SQL independent response")
            assert recall_for_project(conn, pid, store, RuntimeConfig())
    finally:
        db.close()


@pytest.mark.postgres
def test_project_description_and_failed_reports_feed_the_same_query():
    from backend.blackboard import graph_store, node_store
    from backend.persistence.database import Database

    db = Database().configure()
    try:
        with db.connect() as conn:
            pid = graph_store.create_project(
                conn, "Assessment", "SQL query behavior", "Verify", "pentest"
            )
            store = SimpleNamespace(list=lambda _: [SQL, TEMPLATE])
            background = recall_for_project(conn, pid, store, RuntimeConfig())
            assert background[0]["memory_id"] == SQL.id
            assert "任务描述" in background[0]["reason"]
            graph_store.create_report(
                conn,
                pid,
                "amber",
                "Jinja2 模板猜测失败，需要独立验证",
                "medium",
                None,
                [],
                [],
                [],
            )
            negative = recall_for_project(conn, pid, store, RuntimeConfig())
            assert negative[0]["memory_id"] == TEMPLATE.id
            assert "失败方向" in negative[0]["reason"]
            node_store.create_fact(
                conn, pid, "已确认当前输入进入 SQL 查询，能够比较响应。"
            )
            current = recall_for_project(conn, pid, store, RuntimeConfig())
            assert current[0]["memory_id"] == SQL.id
            assert "当前事实" in current[0]["reason"]
    finally:
        db.close()


@pytest.mark.postgres
def test_solved_writer_output_is_reused_by_another_pentest_plan(tmp_path):
    from backend.blackboard import graph_store, node_store
    from backend.core.memory_writer import write_memory
    from backend.persistence.database import Database
    from backend.memory.memory_store import MemoryStore
    from backend.pentest.store import plan_next

    db = Database().configure()
    try:
        store = MemoryStore(db)
        with db.connect() as conn:
            original = graph_store.create_project(
                conn, "Earlier", "Input", "Verify", "web"
            )
            node_store.create_fact(
                conn,
                original,
                "SQL injection union select confirmed by independent query response differences.",
            )
        written = write_memory(db, original, store)
        assert written
        with db.connect() as conn:
            pid = graph_store.create_project(conn, "New", "Scope", "Verify", "pentest")
            node_store.create_fact(
                conn, pid, "当前查询出现 SQL 语法错误，独立响应可比较。"
            )
            runtime = RuntimeConfig()
            methods = recall_for_project(conn, pid, store, runtime)
            assert methods and methods[0]["source_project_id"] == original
            assert recall_for_project(conn, original, store, runtime) == []
            assert (
                recall_for_project(
                    conn, pid, store, RuntimeConfig(memory_inject_mode="off")
                )
                == []
            )
            intent = plan_next(conn, pid, None, "test", methods=methods)
            assert (
                "历史方法" in intent.description
                and methods[0]["memory_id"] in intent.description
            )
            assert plan_next(conn, pid, None, "unchanged", methods=methods) is None
    finally:
        db.close()

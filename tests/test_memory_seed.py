from __future__ import annotations

from backend.core.memory_writer import generalize
from backend.memory.memory_search import _query_terms, search
from backend.memory.memory_seed import MAX_CONTENT_CHARS, load_seed_entries
from backend.memory.memory_store import Memory, _tokenize


class _ListStore:
    """Minimal store surface: search() only needs list(category)."""

    def __init__(self, items):
        self._items = list(items)

    def list(self, category=None):
        return [m for m in self._items if category is None or m.category == category]


def _memory(identifier, content, title="通用解题链条", category="knowledge", tags=None):
    return Memory(
        id=identifier,
        category=category,
        title=title,
        content=content,
        tags=list(tags or []),
        created_at="2026-01-01T00:00:00+00:00",
    )


def test_cjk_runs_keep_bigrams_not_one_giant_token():
    tokens = _tokenize("sql注入漏洞利用")
    assert "sql" in tokens
    assert "注入" in tokens and "漏洞" in tokens
    # The old tokenizer produced exactly one CJK token and nothing else.
    assert len([t for t in tokens if t.isascii() is False]) > 1


def test_chinese_query_reaches_a_related_memory():
    store = _ListStore([_memory("mem_0001", "通用链条：确认入口 → 用 Referer 门绕过认证")])
    hits = search(store, "门绕过认证")
    assert hits and hits[0][1] > 0


def test_chinese_query_does_not_match_unrelated_text():
    store = _ListStore([_memory("mem_0001", "通用链条：确认入口身份并枚举受保护路由")])
    assert search(store, "注入漏洞") == []


def test_short_latin_terms_stay_filtered_but_cjk_kept():
    terms = _query_terms("a 注入")
    assert "注入" in terms
    assert "a" not in terms


def test_generalize_removes_host_path_and_flag():
    text = "在 10.1.2.3:80 读取 http://x/flag.txt 得到 flag{abc}"
    cleaned = generalize(text)
    assert "10.1.2.3" not in cleaned
    assert "http://x/flag.txt" not in cleaned
    assert "flag{abc}" not in cleaned
    assert "<主机>" in cleaned and "<flag>" in cleaned


def test_generalize_replaces_the_challenge_title():
    assert "<题目>" in generalize("在 Xyz Portal 上绕过登录", title="Xyz Portal")


def test_shipped_seed_library_is_valid():
    entries = load_seed_entries()
    assert len(entries) >= 50
    assert len({entry["id"] for entry in entries}) == len(entries)
    for entry in entries:
        assert entry["content"].startswith("通用链条：")
        assert "\n方法：" in entry["content"]
        assert len(entry["content"]) <= MAX_CONTENT_CHARS


def test_shipped_seed_library_stays_generic():
    forbidden = ("xbow", "tsecbench", "bctf", "榜单", "评测集", "writeup")
    for entry in load_seed_entries():
        blob = f"{entry['title']}\n{entry['content']}".lower()
        for marker in forbidden:
            assert marker not in blob, f"{entry['id']} contains {marker}"


def test_seed_library_covers_the_main_technique_families():
    entries = load_seed_entries()
    blob = " ".join(f"{entry['title']} {entry['content']} {entry['tags']}".lower() for entry in entries)
    for technique in ("sql", "ssti", "ssrf", "jwt", "越权", "反序列化", "上传", "提权", "云", "绕过"):
        assert technique in blob, technique


def test_seed_library_is_searchable_in_chinese():
    entries = [dict(id=e["id"], category=e["category"], title=e["title"], tags=e["tags"],
                    content=e["content"]) for e in load_seed_entries()]
    store = _ListStore([_memory(e["id"], e["content"], title=e["title"], category=e["category"], tags=e["tags"])
                        for e in entries])
    for query, expected in (
        ("SQL注入", "SQL 注入"),
        ("模板注入", "模板注入"),
        ("越权", "越权访问"),
        ("请求走私", "请求走私"),
    ):
        hits = search(store, query, limit=1)
        assert hits, query
        assert expected in hits[0][0].title, (query, hits[0][0].title)

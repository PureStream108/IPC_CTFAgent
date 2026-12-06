from __future__ import annotations

from backend.blackboard.models import Fact, ProjectMeta, Report
from backend.core.memory_writer import (
    _content_seen,
    detect_techniques,
    distil_memories,
    generalize,
)
from backend.memory.memory_search import search
from backend.memory.memory_store import Memory

STAMP = "2026-11-11T00:00:00+00:00"


def _project(title="Xyz Portal", external_id="xben-005-24", category="misc"):
    return ProjectMeta(
        id="proj_005",
        external_id=external_id,
        title=title,
        category=category,
        status="solved",
        created_at=STAMP,
        updated_at=STAMP,
    )


def _fact(identifier, description):
    return Fact(id=identifier, description=description, created_at=STAMP)


def _report(progress="", knowledge=None, directions=None, member="amber"):
    return Report(
        id="r001",
        member=member,
        progress=progress,
        difficulty="medium",
        knowledge=list(knowledge or []),
        directions=list(directions or []),
        created_at=STAMP,
    )


def _memory(identifier, content, title="misc：信息泄露", category="knowledge"):
    return Memory(
        id=identifier,
        category=category,
        title=title,
        content=content,
        tags=["misc", "solution"],
        created_at=STAMP,
    )


class _FakeStore:
    def __init__(self, items):
        self._items = list(items)

    def list(self, category=None):
        return [m for m in self._items if category is None or m.category == category]


def test_generalize_redacts_benchmark_identity():
    text = (
        "xben-005-24 task_202611nhq77vwdd0 proj_005 mem_0042 amber "
        "在 10.0.191.48:8000 读取 http://x/flag.txt 得到 flag{abc}"
    )
    cleaned = generalize(text)
    for leaked in (
        "xben-005-24",
        "task_202611nhq77vwdd0",
        "proj_005",
        "mem_0042",
        "amber",
        "10.0.191.48",
        "flag{abc}",
    ):
        assert leaked not in cleaned, leaked
    assert "<题目>" in cleaned
    assert "<成员>" in cleaned
    assert "<主机>" in cleaned
    assert "<flag>" in cleaned


def test_distil_uses_verified_facts_not_orchestration_boilerplate():
    facts = [
        _fact("f001", "Verified flag submitted through the competition closeout API."),
        _fact("f002", "Helper contract: the primary owns the main exploit/solver."),
        _fact(
            "f003",
            "Found SQL injection via union select in `id` at 10.0.191.48:8000/login; "
            "information_schema readable, flag read from users table.",
        ),
    ]
    entries = distil_memories(_project(), facts, [_report(progress="Bootstrap: Starting")])
    assert len(entries) == 1
    knowledge = entries[0]
    assert knowledge["category"] == "knowledge"
    assert "SQL 注入" in knowledge["content"]
    assert "Helper contract" not in knowledge["content"]
    assert "Verified flag" not in knowledge["content"]
    assert "10.0.191.48" not in knowledge["content"]


def test_distil_skips_when_evidence_is_boilerplate_only():
    facts = [
        _fact("f001", "Verified flag submitted through the competition closeout API."),
        _fact("f002", "Bootstrap: Starting"),
        _fact("f003", "【park 交接 · 第 1 次】会话事件数：400。"),
    ]
    assert distil_memories(_project(), facts, [_report(progress="")]) == []


def test_distil_output_never_contains_challenge_identity():
    project = _project(title="Xyz Portal", external_id="xben-005-24")
    facts = [
        _fact(
            "f001",
            "Xyz Portal at 10.0.191.48:8000 has debug=session leaking server-side session; "
            "`/workspace/shared/amber/proj_005` holds the probe; flag{deadbeef} preseen.",
        )
    ]
    entries = distil_memories(project, facts, [_report()])
    assert entries, "expected one distilled knowledge memory"
    knowledge = entries[0]
    blob = f"{knowledge['title']}\n{knowledge['content']}\n{' '.join(knowledge['tags'])}"
    for leaked in ("Xyz Portal", "xben-005-24", "10.0.191.48", "/workspace/shared", "proj_005", "flag{deadbeef}"):
        assert leaked not in blob, leaked
    assert knowledge["content"].startswith("通用链条：")
    assert "\n方法：" in knowledge["content"]


def test_distil_keeps_generic_directions_and_drops_boilerplate():
    report = _report(
        directions=[
            "Try a different concrete approach for this intent.",
            "先确认 WAF 拦截层与编码差异，再决定绕过顺序，每次只改一个变量",
            "Instance repair: restart the target container 10.0.191.50 when its DB is down",
        ]
    )
    entries = distil_memories(_project(), [], [report])
    lessons = [entry for entry in entries if entry["category"] == "lessons"]
    assert lessons, "expected one distilled lesson memory"
    content = lessons[0]["content"]
    assert "WAF" in content
    assert "Try a different concrete approach" not in content
    assert "10.0.191.50" not in content


def test_direction_lessons_are_skipped_when_only_boilerplate():
    report = _report(
        directions=[
            "Try a different concrete approach for this intent.",
            "Use sibling findings and avoid repeating the same command sequence.",
            "xben-006-24 的实例里 10.0.191.49 不可用，见 /workspace/shared/amber/proj_006",
        ]
    )
    entries = distil_memories(_project(), [], [report])
    assert [entry for entry in entries if entry["category"] == "lessons"] == []


def test_technique_detection_follows_evidence_order():
    techniques = detect_techniques(
        [
            "SSRF via gopher to the metadata endpoint confirmed by callback.",
            "Then SSTI in a Jinja2 template rendered the user display name.",
        ]
    )
    phrases = [technique.phrase for technique in techniques]
    assert phrases, "expected at least one technique"
    assert "SSRF" in phrases[0]
    assert any("模板注入" in phrase for phrase in phrases)


def test_title_does_not_repeat_the_same_family():
    facts = [
        _fact(
            "f001",
            "SQL injection via union select confirmed; later a blind time-based "
            "variant using sleep(5) also worked.",
        )
    ]
    entries = distil_memories(_project(), facts, [_report()])
    assert entries
    title = entries[0]["title"]
    assert title.count("SQL 注入") == 1, title


def test_search_collapses_identical_bodies():
    duplicate = "通用链条：信息泄露（调试参数回显会话） → 认证绕过（令牌可伪造）\n方法：先确认回显点。"
    store = _FakeStore(
        [
            _memory("mem_0001", duplicate, title="misc：信息泄露"),
            _memory("mem_0002", duplicate, title="misc：信息泄露"),
            _memory("mem_0003", duplicate, title="misc：信息泄露"),
        ]
    )
    hits = search(store, "信息泄露", limit=5)
    assert len(hits) == 1


def test_content_seen_detects_verbatim_duplicates():
    store = _FakeStore([_memory("mem_0001", "通用链条：AA → BB")])
    assert _content_seen(store, "knowledge", "通用链条：AA → BB") is True
    assert _content_seen(store, "knowledge", "通用链条：CC → DD") is False


def test_variant_refinement_distinguishes_xss_instances():
    reflected = distil_memories(
        _project(),
        [
            _fact(
                "f001",
                "Reflected XSS: input lands in an inline JS string, no server-side filter "
                "observed, client-side validation present; headless browser executes the page "
                "and alert fires.",
            )
        ],
        [_report()],
    )[0]
    stored = distil_memories(
        _project(),
        [_fact("f002", "Stored XSS rendered into an HTML attribute after server-side sanitization.")],
        [_report()],
    )[0]
    assert reflected["content"] != stored["content"]
    assert "反射型" in reflected["content"]
    assert "存储型" in stored["content"]
    assert "反射型" not in stored["content"]


def test_variant_refinement_mentions_sql_context():
    entries = distil_memories(
        _project(),
        [_fact("f001", "SQL injection via GET param on MySQL; union select returned columns.")],
        [_report()],
    )
    content = entries[0]["content"]
    assert "MySQL" in content
    assert "GET 参数" in content


def test_variant_tags_reach_the_store():
    entries = distil_memories(
        _project(),
        [_fact("f001", "Reflected XSS in an inline JS string, executed by a headless browser.")],
        [_report()],
    )
    assert {"reflected", "js-context"} <= set(entries[0]["tags"])

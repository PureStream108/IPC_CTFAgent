from __future__ import annotations

import re
from dataclasses import dataclass

from backend.blackboard import graph_store
from backend.blackboard.models import Fact, ProjectMeta, Report
from backend.memory.memory_seed import FORBIDDEN_MARKERS, load_seed_entries
from backend.memory.memory_store import MemoryStore

# A memory is prior knowledge for the next challenge, not a writeup. One entry
# per project is enough: the generic attack chain that the verified facts show,
# plus one method paragraph built from the curated method library.
MAX_CHAIN_STEPS = 6
MAX_PARAGRAPH_CHARS = 280
MAX_DIRECTION_CHARS = 140
MAX_TAGS = 6
MAX_VARIANTS = 4
MAX_CONTENT_CHARS = 1200
MAX_TITLE_CHARS = 80
MAX_FACT_CHARS = 2000
MAX_EVIDENCE_CHARS = 120_000

_REDACTIONS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"https?://[^\s，。；、）)]+"), "<URL>"),
    (re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}(?::\d{1,5})?\b"), "<主机>"),
    (
        re.compile(
            r"(?<![A-Za-z0-9_.-])[A-Za-z0-9][A-Za-z0-9._-]*\."
            r"(?:com|net|org|io|edu|gov|local|internal|lan|cn)(?::\d{1,5})?",
            re.IGNORECASE,
        ),
        "<域名>",
    ),
    (re.compile(r"(?:/[A-Za-z0-9._$-]+){2,}"), "<路径>"),
    (re.compile(r"\bs\d{3}(?:_[A-Za-z0-9_.-]+)?\b"), "<步骤>"),
    (re.compile(r"\bf\d{3}\b"), "<事实>"),
    (re.compile(r"\b[0-9a-f]{32,}\b", re.IGNORECASE), "<哈希>"),
    (re.compile(r"\b(?:flag|ctf|key|token|secret)\{[^}]{0,200}\}", re.IGNORECASE), "<flag>"),
    (re.compile(r"\b[A-Za-z0-9_+/-]{32,}={0,2}\b"), "<令牌>"),
    # Benchmark / task identity must never reach the shared memory store: the
    # seed library has the same rule (memory_seed.FORBIDDEN_MARKERS), and a
    # memory is read by every later agent.
    (
        re.compile(
            r"\b(?:xben|xbow|bctf|tsecbench|tsec-bench|ipc[-_]ctfagent|ipc[-_]agent)"
            r"[-_]?[A-Za-z0-9_-]*",
            re.IGNORECASE,
        ),
        "<题目>",
    ),
    (re.compile(r"\b[a-z]{2,8}-\d{2,}-\d{2,}\b", re.IGNORECASE), "<题目>"),
    (
        re.compile(
            r"\b(?:task|proj|project|wf|workflow|run|mem|job|agent|seed)"
            r"_[A-Za-z0-9][A-Za-z0-9_-]{2,}\b",
            re.IGNORECASE,
        ),
        "<标识>",
    ),
    (
        re.compile(
            r"\b(?:amber|agate|topaz|sugilite|aventurine|pearl|sapphire"
            r"|jade|obsidian|opal)\b",
            re.IGNORECASE,
        ),
        "<成员>",
    ),
)

# Residual identifiers are checked on raw text that was not produced by the
# curated technique library (report directions). Anything still shaped like an
# address, URL, filesystem path, task id or hash is dropped instead of stored.
_IDENTITY_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b"),
    re.compile(r"https?://", re.IGNORECASE),
    re.compile(r"(?:/[A-Za-z0-9._$-]+){2,}"),
    re.compile(r"\b[a-z]{2,8}-\d{2,}-\d{2,}\b", re.IGNORECASE),
    re.compile(
        r"\b(?:task|proj|project|wf|workflow|run|mem|job|agent)_[A-Za-z0-9_-]{3,}\b",
        re.IGNORECASE,
    ),
    re.compile(r"\b[0-9a-f]{32,}\b", re.IGNORECASE),
)

# Text that only describes the orchestration around a solve, not the technique.
_BOILERPLATE: tuple[re.Pattern[str], ...] = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"verified flag submitted",
        r"competition closeout",
        r"bootstrap:\s*starting",
        r"helper contract",
        r"verified flag submission",
        r"park\s*交接",
        r"软截止",
        r"冷却\s*≈",
        r"会话事件数",
        r"最后命令与输出",
        r"已排除方向",
        r"已确认事实",
        r"try a different concrete approach",
        r"use sibling findings",
        r"avoid repeating the same command",
        r"^\s*[\-–—=*#>\s]*$",
    )
)


def generalize(
    text: str,
    *,
    title: str | None = None,
    external_id: str | None = None,
) -> str:
    """Strip the challenge-specific parts out of one sentence.

    Hosts, URLs, paths, hashes, tokens, step ids, member names, task ids and
    the challenge's own title are what make a memory useless to a later agent,
    so they become placeholders before anything is stored.
    """

    value = str(text or "")
    for specific in (title, external_id):
        cleaned = str(specific or "").strip()
        if cleaned:
            value = value.replace(cleaned, "<题目>")
    for pattern, replacement in _REDACTIONS:
        value = pattern.sub(replacement, value)
    return " ".join(value.split())


def _clip(text: str, limit: int) -> str:
    value = " ".join(str(text or "").split())
    if len(value) <= limit:
        return value
    return value[: limit - 1].rstrip("，。；,.; ") + "…"


def _clip_content(text: str, limit: int) -> str:
    """Clip a multi-line memory body while keeping its line structure."""

    value = "\n".join(
        line.strip() for line in str(text or "").splitlines() if line.strip()
    )
    if len(value) <= limit:
        return value
    return value[: limit - 1].rstrip("，。；,.; \n") + "…"


def _unique(values) -> list[str]:
    seen: set[str] = set()
    output: list[str] = []
    for value in values:
        key = value.strip()
        if not key or key in seen:
            continue
        seen.add(key)
        output.append(key)
    return output


def _normalized(text: str) -> str:
    return " ".join(str(text or "").split()).lower()


def _is_boilerplate(text: str) -> bool:
    value = " ".join(str(text or "").split())
    if len(value) < 12:
        return True
    return any(pattern.search(value) for pattern in _BOILERPLATE)


def _has_residual_identity(text: str) -> bool:
    return any(pattern.search(text) for pattern in _IDENTITY_PATTERNS)


@dataclass(frozen=True)
class Technique:
    key: str
    phrase: str
    cue: str
    tags: tuple[str, ...]


# Classes the curated seed library does not name explicitly. Every phrase and
# cue here is deliberately generic: no product, benchmark or challenge names.
_CUSTOM_TECHNIQUES: dict[str, Technique] = {
    "xss": Technique(
        "xss",
        "XSS：反射/存储与执行判据",
        "先确认反射点与输出上下文（HTML、属性、JS 字符串），再用最小可执行载荷验证；"
        "服务端与客户端过滤要分开定位，最后以浏览器真实执行（alert/回调）作为判据。",
        ("xss", "web"),
    ),
    "session-forge": Technique(
        "session-forge",
        "会话 Cookie 伪造：签名缺失或可预测",
        "先检查会话/令牌是否由服务端签名：无签名、弱密钥或可预测的加密结构都能离线伪造；"
        "用合法与非法 cookie 的差异确认判据，再构造最小的伪造对象。",
        ("session", "auth", "cookie"),
    ),
    "debug-console": Technique(
        "debug-console",
        "调试控制台/异常页 RCE",
        "先确认调试器或交互控制台是否暴露（异常页、console、evalex），再在其中执行最小命令验证；"
        "注意把“端点存在”和“可执行”分开证明。",
        ("rce", "debug"),
    ),
    "nosql": Technique(
        "nosql",
        "查询注入：NoSQL/GraphQL 拼接",
        "把可控值送进查询构造器，观察返回差异与报错；NoSQL 用操作符或 $where 注入，"
        "GraphQL 用参数拼接或内省，先证明可控再提取数据。",
        ("nosql", "graphql", "injection"),
    ),
    "exposed-service": Technique(
        "exposed-service",
        "暴露的内部服务（未鉴权 FastCGI/管理端口）",
        "枚举可达的内部端口与服务指纹，确认是否存在未鉴权的管理面或 FastCGI/FPM 直连；"
        "用最小请求验证参数可控，再升级到文件读取或命令执行。",
        ("service", "unauth"),
    ),
    "php-juggle": Technique(
        "php-juggle",
        "PHP 类型混淆与松散比较",
        "确认比较是否松散（==、in_array 非严格模式、数字字符串）；用 0e 魔法哈希或类型转换触发分支差异，"
        "先做真/假对照再构造绕过。",
        ("php", "logic"),
    ),
    "env-defect": Technique(
        "env-defect",
        "环境/实例缺陷判定与重试",
        "先区分“没打通”和“目标不可用”：验证端口与依赖服务，再判断实例是否缺依赖（如数据库不可达）；"
        "缺依赖时记录证据并申请恢复，不要重复同一失败变体。",
        ("infra", "verification"),
    ),
}

_SEED_CACHE: dict[str, Technique] | None = None


def _seed_techniques() -> dict[str, Technique]:
    """The curated method library, keyed by seed id, with its first method sentence."""

    global _SEED_CACHE
    if _SEED_CACHE is not None:
        return _SEED_CACHE
    techniques: dict[str, Technique] = {}
    try:
        entries = load_seed_entries()
    except Exception:  # a missing/!valid seed file must not break postprocessing
        entries = []
    for entry in entries:
        if str(entry.get("category") or "") not in ("knowledge", "exploit"):
            continue
        content = str(entry.get("content") or "")
        cue = ""
        if "方法：" in content:
            cue = content.split("方法：", 1)[1].strip()
            cue = re.split(r"(?<=。)", cue, maxsplit=1)[0].strip()
        techniques[str(entry["id"])] = Technique(
            key=str(entry["id"]),
            phrase=str(entry.get("title") or "").strip(),
            cue=_clip(cue or str(entry.get("title") or ""), MAX_PARAGRAPH_CHARS),
            tags=tuple(str(tag) for tag in entry.get("tags") or () if str(tag).strip()),
        )
    _SEED_CACHE = techniques
    return techniques


def _technique(key: str) -> Technique | None:
    if key in _CUSTOM_TECHNIQUES:
        return _CUSTOM_TECHNIQUES[key]
    return _seed_techniques().get(key)


# Evidence-signal → generic technique. Order only matters for signals that
# match the same position; the chain order follows the evidence itself, which
# is the members' verified-facts order (shallow → deep).
_SIGNALS: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(pattern, re.IGNORECASE), key)
    for pattern, key in (
        (r"\bsql\s*inject|\bsqli\b|union\s+select|information_schema|sqlmap|报错注入", "seed_0001"),
        (r"blind\s*sql|time[-\s]?based|盲注|sleep\(\d|benchmark\(", "seed_0002"),
        (r"ssti|template\s*injection|模板注入|jinja2?|\btwig\b|\{\{\s*\d", "seed_0005"),
        (r"\bssrf\b|server[-\s]?side\s*request|169\.254\.169\.254|gopher://|内网(?:探测|请求)", "seed_0006"),
        (r"\blfi\b|local\s*file\s*inclusion|path\s*traversal|\.\./|php://filter|任意文件(?:读取|包含)|文件包含", "seed_0007"),
        (r"file\s*upload|文件上传|webshell|multipart/form-data", "seed_0008"),
        (r"command\s*injection|shell\s*injection|命令注入|os\.system|subprocess|命令执行", "seed_0009"),
        (r"deseriali[sz]|unserialize|反序列化|__wakeup|__destruct|php\s*object|pickle|ysoserial|gadget\s*chain|__PHP_Incomplete_Class", "seed_0010"),
        (r"\bxxe\b|xml\s*external|实体注入|\bdoctype\b|SYSTEM\s+[\"']", "seed_0011"),
        (r"\bidor\b|越权|insecure\s*direct|broken\s*access|horizontal\s*(?:priv|access)", "seed_0012"),
        (r"\bjwt\b|json\s*web\s*token|alg\s*[=:]\s*[\"']?none|unsigned\s*token|签名绕过", "seed_0013"),
        (r"business\s*logic|逻辑漏洞|payment|amount|negative\s*(?:amount|value)|业务逻辑", "seed_0014"),
        (r"race\s*condition|race\s*window|并发|toctou|double[-\s]spend", "seed_0015"),
        (r"cache\s*poison|host\s*header\s*injection|缓存投毒", "seed_0016"),
        (r"prototype\s*pollution|__proto__|原型链", "seed_0017"),
        (
            r"debug\s*[=:]|server[-\s]?side\s*session|session\s*content|源码泄露|source\s*leak"
            r"|备份文件|backup\s*file|\.git\b|config(?:uration)?\s*leak|信息泄露"
            r"|html\s*comment.*(?:password|credential|test)|leaks?\s+(?:the\s+)?(?:session|source|credentials?)",
            "seed_0018",
        ),
        (r"\bgraphql\b|\bswagger\b|openapi|/api/\w", "seed_0019"),
        (r"\bcors\b|access-control-allow-origin|跨域", "seed_0020"),
        (r"weak\s*crypto|predictable|hardcoded\s*(?:secret|key)|可预测|弱加密|aes[-\s]cbc|padding\s*oracle|固定密钥|固定\s*iv", "seed_0022"),
        (r"ret2libc|stack\s*overflow|栈溢出|偏移定位", "seed_0026"),
        (r"\bcanary\b|\bpie\b|\baslr\b", "seed_0027"),
        (r"format\s*string|格式化字符串", "seed_0028"),
        (r"\bheap\b|\buaf\b|tcache|堆利用", "seed_0029"),
        (r"\borw\b|seccomp|沙箱", "seed_0031"),
        (r"reverse\s*engineer|逆向|keygen|注册机|算法还原", "seed_0032"),
        (r"obfuscat|混淆|vm\s*protect", "seed_0033"),
        (r"side[-\s]channel|侧信道|逐字节|byte[-\s]by[-\s]byte", "seed_0037"),
        (r"cve-\d{4}-\d+|已知漏洞|exploit-db", "seed_0039"),
        (r"privilege\s*escalation|privesc|提权|sudo|suid", "seed_0041"),
        (r"lateral\s*movement|横向|pivot|\bsmb\b", "seed_0043"),
        (r"reverse\s*shell|tunnel|隧道|代理链", "seed_0045"),
        (r"default\s+(?:credential|password|creds)|test:test|默认(?:口令|密码|凭据)|默认测试", "seed_0046"),
        (r"request\s*smuggling|请求走私|cl\.te|te\.cl", "seed_0059"),
        (r"parameter\s*pollution|\bhpp\b|参数污染", "seed_0063"),
        (r"second[-\s]order|二次注入|stored\s*inject", "seed_0064"),
        (r"rate[-\s]limit|限速|封禁绕过", "seed_0060"),
        (r"waf\s*(?:identif|bypass)|绕过\s*waf|waf\s*拦截|wafw00f", "seed_0058"),
        (r"\bxss\b|cross[-\s]site\s*scripting|反射型|存储型|document\.write\(|alert\(", "xss"),
        (
            r"flask\s*session|signed\s*session|itsdangerous|secret_key|session\s*cookie.*(?:forge|sign)"
            r"|无签名|no\s*(?:integrity|signature)\s*(?:check|verification)|base64\s*\(\s*php\s*serialize",
            "session-forge",
        ),
        (r"werkzeug\s*debugger|debug\s*console|evalex|interactive\s*console|调试控制台", "debug-console"),
        (r"nosql|mongo(?:db)?\b.*(?:inject|operator|query)|\$where|\$ne\b", "nosql"),
        (r"php-fpm|fastcgi|exposed\s*(?:service|port)|未授权\s*服务|unauthenticated\s*service", "exposed-service"),
        (r"type\s*juggl|loose\s*comparison|==\s*0e|magic\s*hash|类型混淆", "php-juggle"),
        (
            r"no\s*mysql|missing\s*database|database.*unavailable|instance\s*(?:repair|broken)"
            r"|target.*unreachable|实例(?:不可用|修复)",
            "env-defect",
        ),
    )
)


def detect_techniques(chunks: list[str]) -> list[Technique]:
    """Map ordered evidence to generic techniques, first mention wins."""

    found: list[Technique] = []
    seen: set[str] = set()
    for chunk in chunks:
        text = chunk[:4000]
        matches: list[tuple[int, str]] = []
        for pattern, key in _SIGNALS:
            if key in seen:
                continue
            match = pattern.search(text)
            if match:
                matches.append((match.start(), key))
        for _position, key in sorted(matches):
            if key in seen:
                continue
            technique = _technique(key)
            if technique is None:
                continue
            seen.add(key)
            found.append(technique)
            if len(found) >= MAX_CHAIN_STEPS:
                return found
    return found


# Variant dimensions: two challenges of the same technique class are only
# equal prior knowledge if they exercised the same variant. Fragments are
# authored here (generic wording) so no evidence text is copied into the store.
def _variant(
    pattern: str, fragment: str, tag: str
) -> tuple[re.Pattern[str], str, str]:
    return (re.compile(pattern, re.IGNORECASE), fragment, tag)


_VARIANT_SPECS: dict[str, tuple[tuple[re.Pattern[str], str, str], ...]] = {
    "xss": (
        _variant(r"reflect|反射", "反射型", "reflected"),
        _variant(r"stored|存储型|persist", "存储型", "stored"),
        _variant(
            r"inline\s*js|js\s*string|document\.write|javascript\s*context|script\s*(?:tag|context)",
            "JS 字符串上下文",
            "js-context",
        ),
        _variant(r"html\s*(?:context|comment)|attribute\s*context|属性上下文", "HTML/属性上下文", "html-context"),
        _variant(r"client[-\s]*side\s*(?:filter|validat)|客户端过滤|客户端校验", "客户端过滤", "client-filter"),
        _variant(r"no\s*server[-\s]*side\s*(?:filter|sanitiz)|服务端无过滤", "服务端无过滤", "server-no-filter"),
        _variant(r"headless|browser\s*execut|浏览器执行", "headless 浏览器执行", "headless"),
        _variant(r"\balert\b|alert\(", "alert 执行判据", "alert"),
    ),
    "seed_0001": (
        _variant(r"mysql|mariadb", "MySQL", "mysql"),
        _variant(r"sqlite", "SQLite", "sqlite"),
        _variant(r"postgres", "PostgreSQL", "postgres"),
        _variant(r"mssql|sql\s*server", "MSSQL", "mssql"),
        _variant(r"get\s*(?:param|参数)|query\s*param|url\s*param", "GET 参数", "get-param"),
        _variant(r"post\s*(?:param|参数|body)", "POST 参数", "post-param"),
        _variant(r"cookie\s*(?:inject|param)|header\s*(?:inject|param)", "Cookie/Header 注入点", "header-param"),
        _variant(r"waf", "存在 WAF", "waf"),
    ),
    "seed_0002": (
        _variant(r"boolean|布尔", "布尔盲注", "boolean"),
        _variant(r"time[-\s]?based|时间盲注|sleep\(", "时间盲注", "time-based"),
        _variant(r"mysql|mariadb", "MySQL", "mysql"),
        _variant(r"sqlite", "SQLite", "sqlite"),
        _variant(r"postgres", "PostgreSQL", "postgres"),
    ),
    "seed_0003": (
        _variant(r"double\s*encod|双重编码|url\s*encod", "编码绕过", "encoding"),
        _variant(r"inline\s*comment|内联注释|/\*", "内联注释", "comment"),
        _variant(r"waf", "存在 WAF", "waf"),
    ),
    "seed_0005": (
        _variant(r"jinja2?", "Jinja2", "jinja2"),
        _variant(r"twig", "Twig", "twig"),
        _variant(r"smarty", "Smarty", "smarty"),
        _variant(r"freemarker", "Freemarker", "freemarker"),
        _variant(r"sandbox|沙箱", "沙箱环境", "sandbox"),
    ),
    "seed_0006": (
        _variant(r"169\.254\.169\.254|metadata|云元数据", "云元数据面", "metadata"),
        _variant(r"gopher://|gopher", "gopher 协议", "gopher"),
        _variant(r"dns\s*rebind|dns重绑定", "DNS 重绑定", "dns-rebinding"),
        _variant(r"internal\s*port|内网端口", "内网端口探测", "internal-port"),
    ),
    "seed_0007": (
        _variant(r"php://filter", "php filter 链", "php-filter"),
        _variant(r"\.\./|traversal|路径穿越", "路径穿越", "traversal"),
        _variant(r"log\s*poison|日志投毒|access\.log", "日志投毒", "log-poison"),
    ),
    "seed_0008": (
        _variant(r"content-type\s*(?:bypass|校验|check)", "Content-Type 校验", "content-type"),
        _variant(r"扩展名|double\s*extension|解析链", "解析链/扩展名", "extension"),
        _variant(r"\.htaccess|htaccess", "htaccess 解析", "htaccess"),
        _variant(r"webshell", "webshell 落地", "webshell"),
    ),
    "seed_0009": (
        _variant(r"filter|过滤|blacklist|黑名单", "存在意图过滤", "filtered"),
        _variant(r"curl|wget", "命令拼接进外部请求", "http-call"),
        _variant(r"blind|盲|无回显", "无回显执行", "blind"),
    ),
    "seed_0010": (
        _variant(r"php\s*(?:serial|object|unserial)|__wakeup|__destruct", "PHP 反序列化", "php"),
        _variant(r"java\s*serial|ysoserial|ObjectInputStream", "Java 反序列化", "java"),
        _variant(r"pickle", "Python pickle", "pickle"),
        _variant(r"gadget|利用链", "gadget 链", "gadget"),
    ),
    "seed_0011": (
        _variant(r"oob|带外|dnslog|collaborator", "带外读取", "oob"),
        _variant(r"blind|盲", "盲 XXE", "blind"),
        _variant(r"php://filter", "php filter", "php-filter"),
    ),
    "seed_0012": (
        _variant(r"水平|horizontal", "水平越权", "horizontal"),
        _variant(r"垂直|vertical", "垂直越权", "vertical"),
        _variant(r"admin|管理员|后台", "后台/管理员面", "admin"),
    ),
    "seed_0013": (
        _variant(r"alg.{0,6}none|none\s*算法", "alg=none", "alg-none"),
        _variant(r"weak\s*key|弱密钥|爆破密钥|guess.*secret", "弱密钥", "weak-key"),
        _variant(r"kid\s*(?:inject|注入)", "kid 注入", "kid"),
    ),
    "session-forge": (
        _variant(r"flask|itsdangerous", "Flask 签名会话", "flask"),
        _variant(r"aes[-\s]cbc|cbc|padding", "AES-CBC 可预测", "aes-cbc"),
        _variant(r"serialize|序列化", "序列化会话体", "serialized"),
        _variant(r"无签名|no\s*signature|unsigned|no\s*integrity", "无签名校验", "no-signature"),
    ),
    "debug-console": (
        _variant(r"werkzeug", "Werkzeug 调试器", "werkzeug"),
        _variant(r"evalex", "EVALEX 执行", "evalex"),
        _variant(r"console|控制台", "交互控制台", "console"),
    ),
    "exposed-service": (
        _variant(r"fastcgi", "FastCGI", "fastcgi"),
        _variant(r"php-fpm|fpm", "php-fpm", "php-fpm"),
        _variant(r"admin\s*port|管理端口|9000", "管理端口", "admin-port"),
    ),
    "php-juggle": (
        _variant(r"0e|magic\s*hash|魔法哈希", "0e 魔法哈希", "magic-hash"),
        _variant(r"loose|==|松散", "松散比较", "loose-compare"),
    ),
    "nosql": (
        _variant(r"\$ne|\$gt|\$where|操作符", "NoSQL 操作符注入", "operator"),
        _variant(r"graphql", "GraphQL 拼接", "graphql"),
        _variant(r"introspection|内省", "GraphQL 内省", "introspection"),
    ),
    "seed_0014": (
        _variant(r"negative|负数", "负数/边界值", "negative"),
        _variant(r"payment|支付|退款", "支付与额度", "payment"),
    ),
    "seed_0015": (
        _variant(r"parallel|并发|race", "并发窗口", "parallel"),
        _variant(r"toctou|窗口", "TOCTOU", "toctou"),
    ),
    "seed_0016": (
        _variant(r"host\s*header|主机头", "主机头注入", "host-header"),
        _variant(r"cache|缓存", "缓存层", "cache"),
    ),
    "seed_0017": (_variant(r"__proto__|prototype", "原型链", "prototype"),),
    "seed_0018": (
        _variant(r"debug\s*[=:]", "调试参数回显", "debug-param"),
        _variant(r"session\s*content|服务端会话", "服务端会话泄露", "session-dump"),
        _variant(r"源码泄露|source\s*leak|backup|备份|\.git", "源码/备份泄露", "source-leak"),
        _variant(r"html\s*comment|注释", "HTML 注释泄露", "html-comment"),
    ),
    "seed_0019": (
        _variant(r"graphql", "GraphQL", "graphql"),
        _variant(r"/api/|api\s*(?:endpoint|接口)", "REST 接口面", "rest"),
        _variant(r"swagger|openapi", "Swagger/OpenAPI", "swagger"),
    ),
    "seed_0022": (
        _variant(r"predictable|可预测", "可预测令牌", "predictable"),
        _variant(r"hardcoded|固定密钥|hardcoded\s*key", "硬编码密钥", "hardcoded-key"),
        _variant(r"aes[-\s]cbc|cbc|padding", "AES-CBC 结构", "aes-cbc"),
    ),
    "seed_0046": (
        _variant(r"default\s*(?:credential|password)|默认口令|test:test", "默认口令", "default-creds"),
        _variant(r"html\s*comment|注释.*(?:口令|密码|test)", "注释泄露凭据", "comment-creds"),
    ),
    "env-defect": (
        _variant(r"no\s*mysql|missing\s*database|数据库不可用|db.*down", "依赖服务缺失", "missing-db"),
        _variant(r"unreachable|不可用|timeout", "目标不可达", "unreachable"),
    ),
}


def _variant_fragments(
    technique: Technique, evidence_text: str
) -> list[tuple[str, str]]:
    """Return ``(fragment, tag)`` pairs observed for one technique, in spec order."""

    specs = _VARIANT_SPECS.get(technique.key, ())
    fragments: list[tuple[str, str]] = []
    seen: set[str] = set()
    for pattern, fragment, tag in specs:
        if fragment in seen:
            continue
        if pattern.search(evidence_text):
            seen.add(fragment)
            fragments.append((fragment, tag))
        if len(fragments) >= MAX_VARIANTS:
            break
    return fragments



def _evidence_chunks(facts: list[Fact], reports: list[Report]) -> list[str]:
    chunks: list[str] = []
    budget = MAX_EVIDENCE_CHARS
    for fact in facts:
        if str(getattr(fact, "id", "")) in ("origin", "goal"):
            continue
        text = " ".join(str(getattr(fact, "description", "") or "").split())[:MAX_FACT_CHARS]
        if not text or _is_boilerplate(text):
            continue
        chunks.append(text)
        budget -= len(text)
        if budget <= 0:
            return chunks
    for report in reports:
        candidates = [getattr(report, "progress", "")]
        candidates.extend(getattr(report, "knowledge", []) or [])
        for raw in candidates:
            text = " ".join(str(raw or "").split())[:MAX_FACT_CHARS]
            if text and not _is_boilerplate(text):
                chunks.append(text)
    return chunks


def _directions(reports: list[Report], project: ProjectMeta) -> list[str]:
    directions: list[str] = []
    title = getattr(project, "title", None)
    external_id = getattr(project, "external_id", None)
    for report in reports:
        for raw in getattr(report, "directions", []) or []:
            text = " ".join(str(raw or "").split())
            if not text or _is_boilerplate(text):
                continue
            # A direction that names a host, path, hash or task id is advice
            # about one instance, not reusable knowledge: drop it entirely
            # instead of storing a redacted-but-useless sentence.
            if _leaks_identity(text, project=project):
                continue
            if _has_residual_identity(text):
                continue
            cleaned = generalize(text, title=title, external_id=external_id)
            if len(cleaned) < 16 or _has_residual_identity(cleaned):
                continue
            directions.append(_clip(cleaned, MAX_DIRECTION_CHARS))
    return _unique(directions)[:4]


def _leaks_identity(*texts: str, project: ProjectMeta) -> bool:
    blob = "\n".join(texts).lower()
    for marker in FORBIDDEN_MARKERS:
        if marker in blob:
            return True
    for value in (getattr(project, "title", None), getattr(project, "external_id", None)):
        cleaned = str(value or "").strip().lower()
        if cleaned and cleaned in blob:
            return True
    return False


def _short_phrase(phrase: str) -> str:
    return phrase.split("：", 1)[0].strip() or phrase.strip()


def distil_memories(
    project: ProjectMeta,
    facts: list[Fact],
    reports: list[Report],
) -> list[dict]:
    """Turn one finished project into reusable, de-identified memories.

    The chain is derived from the members' verified facts (not from the
    orchestration intents, whose descriptions are bootstrap boilerplate), and
    the wording comes from the curated method library, so no host, path,
    payload or challenge name can reach the store.
    """

    entries: list[dict] = []
    chunks = _evidence_chunks(facts, reports)
    techniques = detect_techniques(chunks)
    if techniques:
        evidence_text = "\n".join(chunks)
        variant_map = {
            technique.key: _variant_fragments(technique, evidence_text)
            for technique in techniques
        }
        chain_parts: list[str] = []
        for technique in techniques:
            variants = [fragment for fragment, _tag in variant_map.get(technique.key, [])]
            phrase = technique.phrase
            if variants:
                phrase = f"{phrase}（{'、'.join(variants)}）"
            chain_parts.append(_clip(phrase, 90))
        chain = " → ".join(chain_parts)
        cues = "；".join(
            _unique([_clip(technique.cue, MAX_PARAGRAPH_CHARS) for technique in techniques[:4]])
        )
        content = _clip_content(f"通用链条：{chain}\n方法：{cues}", MAX_CONTENT_CHARS)

        first = techniques[0]
        first_variants = [
            fragment for fragment, _tag in variant_map.get(first.key, [])
        ][:2]
        first_label = _short_phrase(first.phrase)
        if first_variants:
            first_label = f"{first_label}（{'、'.join(first_variants)}）"
        title_parts = [first_label]
        seen_short: set[str] = {_short_phrase(techniques[0].phrase)}
        other_names: list[str] = []
        for item in techniques[1:]:
            name = _short_phrase(item.phrase)
            if name in seen_short:
                continue
            seen_short.add(name)
            other_names.append(name)
        if other_names:
            title_parts.append(other_names[0])
        title = _clip(f"{project.category}：{' → '.join(title_parts)}", MAX_TITLE_CHARS)

        tags = _unique(
            [project.category, "solution"]
            + [tag for technique in techniques for tag in technique.tags]
            + [
                tag
                for technique in techniques
                for _fragment, tag in variant_map.get(technique.key, [])
            ]
        )[:MAX_TAGS]
        if not _leaks_identity(title, content, " ".join(tags), project=project):
            entries.append(
                {
                    "category": "knowledge",
                    "title": title,
                    "content": content,
                    "tags": tags,
                }
            )

    directions = _directions(reports, project)
    if directions:
        title = f"{project.category}：下次提前尝试的方向"
        content = _clip_content("；".join(directions), MAX_CONTENT_CHARS)
        if not _leaks_identity(title, content, project=project):
            entries.append(
                {
                    "category": "lessons",
                    "title": title,
                    "content": content,
                    "tags": _unique([project.category, "lessons"])[:MAX_TAGS],
                }
            )
    return entries


def _content_seen(memory: MemoryStore, category: str, content: str) -> bool:
    """Skip a distillation that the store already holds verbatim."""

    target = _normalized(content)
    try:
        items = memory.list(category)
    except Exception:
        return False
    return any(_normalized(item.content) == target for item in items)


def write_memory(
    db,
    project_id: str,
    memory: MemoryStore,
    diamond_adapter=None,
    *,
    connection=None,
    mirror: bool = True,
) -> list:
    """Distil a finished project into reusable memories.

    The output is deliberately thin: one generic attack chain with a method
    paragraph, and the directions worth trying earlier next time. Detailed
    transcripts, payloads and the flag stay in the project artifacts, where
    they belong. Identical content is never stored twice.
    """

    del diamond_adapter  # reserved for a future summarising pass

    if connection is None:
        with db.connect() as own_connection:
            detail = graph_store.project_detail(own_connection, project_id)
    else:
        detail = graph_store.project_detail(connection, project_id)
    if detail is None:
        raise RuntimeError(f"project {project_id} not found")

    written = []
    for entry in distil_memories(detail.project, detail.facts, detail.reports):
        if _content_seen(memory, entry["category"], entry["content"]):
            continue
        written.append(
            memory.add(
                entry["category"],
                entry["title"],
                entry["content"],
                entry["tags"],
                project_id=project_id,
                connection=connection,
                mirror=mirror,
            )
        )
    return written

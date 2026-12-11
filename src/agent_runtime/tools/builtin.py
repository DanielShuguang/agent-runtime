"""内置工具集合。

工具实现本身很简单，价值在于它们都必须经由 :class:`~agent_runtime.tools.gateway.Gateway`
调用——工具函数这里只写"纯执行"，不含重试、审计、权限。

默认后端全部**离线可用**（标准库、无第三方依赖）：
- ``web_search``：DuckDuckGo HTML 版，失败自动回落 Bing；两者都失败才报错；
- ``fetch_page``：urllib + HTMLParser 抽正文；
- ``summarize``：抽取式摘要（确定性、可复现），真模型摘要留给 planner/LLM 层；
- ``send_email``：有 SMTP 配置走 SMTP，否则写本地 outbox 文件（评测与演示用）。
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import smtplib
import socket
import urllib.parse
import urllib.request
from email.message import EmailMessage
from email.policy import SMTP as SMTP_POLICY
from html import unescape as _unescape
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, ClassVar

from .gateway import ToolSpec

#: 搜索结果与网页抓取的默认 UA。没有 UA 时部分站点直接 403。
_USER_AGENT = "Mozilla/5.0 (compatible; agent-runtime/0.1; +https://example.invalid)"
#: Bing 会拦截明显的脚本 UA，搜索兜底时使用浏览器 UA。
_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
_MAX_PAGE_CHARS = 20_000
#: 单次抓取最多读入的字节数；防止一个超大页面把内存/评测时间拖垮。
_MAX_RESPONSE_BYTES = 2_000_000
#: 允许的端口：标准 Web 端口，以及高位端口（内网服务通常不在这些端口白名单语义内）。
_ALLOWED_PORTS = frozenset({80, 443})


def _is_public_ip(value: str) -> bool:
    """判断一个 IP 是否属于"公网可路由"范围。

    ``ipaddress`` 的属性覆盖回环、私网、链路本地、保留、组播等；再显式挡掉
    云厂商元数据地址与 ``0.0.0.0``。
    """
    try:
        ip = ipaddress.ip_address(value)
    except ValueError:
        return False
    if ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_reserved:
        return False
    if ip.is_multicast or ip.is_unspecified:
        return False
    return str(ip) not in {"169.254.169.254", "100.100.100.200"}


def _validate_fetch_url(url: str) -> None:
    """抓取前的 SSRF 防护：只允许公网 http/https。

    检查字面量 IP 与 DNS 解析结果的**每一个**地址（防 ``127.0.0.1``、``10.x``、
    ``169.254.169.254`` 以及解析到内网的域名）。DNS 解析失败时放行——真正发起
    请求也会失败，但这样离线测试与临时 DNS 故障不会被误伤。
    """
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme.lower() not in ("http", "https"):
        raise ValueError(f"只允许 http/https URL，收到 {parsed.scheme or '<empty>'}")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ValueError("URL 缺少主机名")
    if host in {"localhost", "localhost.localdomain"} or host.endswith(
        (".localhost", ".local", ".internal")
    ):
        raise ValueError(f"拒绝访问本机/内网地址：{host}")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"URL 端口不合法：{parsed.port}") from exc
    if port is not None and port not in _ALLOWED_PORTS and port < 1024:
        raise ValueError(f"拒绝访问特权端口：{port}")
    try:
        candidates = [str(ipaddress.ip_address(host))]
    except ValueError:
        try:
            infos = socket.getaddrinfo(host, port or 443, type=socket.SOCK_STREAM)
        except OSError:
            return
        candidates = sorted({info[4][0] for info in infos})
    for candidate in candidates:
        if not _is_public_ip(candidate):
            raise ValueError(f"拒绝访问内网地址：{host} -> {candidate}")


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """逐跳校验重定向目标，避免 302 把公网 URL 带到内网。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        _validate_fetch_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _http_get(
    url: str,
    *,
    timeout: float = 15.0,
    headers: dict[str, str] | None = None,
) -> str:
    """HTTP GET 并解码为文本。测试通过 monkeypatch 这个函数来离线。

    真实请求带重定向校验、响应大小上限，并要求服务端返回未经压缩的正文
    （``Accept-Encoding: identity``），避免把 gzip 字节当文本解码。
    """
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": _USER_AGENT,
            "Accept-Encoding": "identity",
            **(headers or {}),
        },
    )
    opener = urllib.request.build_opener(_SafeRedirectHandler)
    with opener.open(request, timeout=timeout) as response:
        raw = response.read(_MAX_RESPONSE_BYTES + 1)
        charset = response.headers.get_content_charset() or "utf-8"
    if len(raw) > _MAX_RESPONSE_BYTES:
        raw = raw[:_MAX_RESPONSE_BYTES]
    return raw.decode(charset, errors="replace")


# ---- web_search -------------------------------------------------------------


class _DuckDuckGoParser(HTMLParser):
    """解析 DuckDuckGo HTML 版结果页（``result__a`` / ``result__snippet``）。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.items: list[dict[str, str]] = []
        self._mode: str | None = None
        self._href = ""
        self._title: list[str] = []
        self._snippet: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "a":
            return
        attr = {k: v or "" for k, v in attrs}
        classes = attr.get("class", "")
        if "result__a" in classes:
            self._mode = "title"
            self._href = attr.get("href", "")
            self._title = []
            self._snippet = []
        elif "result__snippet" in classes and self._mode == "snippet":
            self._mode = "snippet"

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._mode == "title" and self._title:
            self.items.append(
                {
                    "title": " ".join("".join(self._title).split()),
                    "url": _decode_ddg_url(self._href),
                    "snippet": "",
                }
            )
            self._mode = "snippet"
        elif tag == "a" and self._mode == "snippet" and self._snippet and self.items:
            self.items[-1]["snippet"] = " ".join("".join(self._snippet).split())
            self._mode = None

    def handle_data(self, data: str) -> None:
        if self._mode == "title":
            self._title.append(data)
        elif self._mode == "snippet":
            self._snippet.append(data)


def _decode_ddg_url(href: str) -> str:
    """DDG 的结果链接可能是 ``//duckduckgo.com/l/?uddg=<encoded>``，解出真实地址。"""
    if href.startswith("//"):
        href = "https:" + href
    parsed = urllib.parse.urlparse(href)
    if parsed.path.endswith("/l/") or parsed.path == "/l":
        target = urllib.parse.parse_qs(parsed.query).get("uddg")
        if target:
            return target[0]
    return href


_BING_ITEM = re.compile(r'<li class="b_algo".*?</li>', re.DOTALL)
_BING_TITLE = re.compile(r'<h2[^>]*>\s*<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', re.DOTALL)
_BING_SNIPPET = re.compile(r"<p[^>]*>(.*?)</p>", re.DOTALL)


def _strip_tags(fragment: str) -> str:
    """去掉标签、折叠空白，用于 Bing 结果的标题与摘要。"""
    return " ".join(re.sub(r"<[^>]+>", " ", fragment).split())


_DOC_PATH_HINTS = ("/doc", "/docs", "/tutorial", "/learn", "/guide", "/reference", "/manual")


def _item_score(item: dict[str, str]) -> int:
    """给搜索结果打一个粗略的质量分：文档页优先、首页降权。

    这样做不是为了"猜哪个结果最权威"，而是避免把站点首页排在第一——首页
    往往依赖 JavaScript 渲染，抓下来只有兜底提示。排序必须稳定，评测才可复现。
    """
    parsed = urllib.parse.urlparse(item.get("url", ""))
    path = parsed.path.rstrip("/")
    host = parsed.netloc.lower()
    score = 0
    if not path:
        score -= 2  # 站点首页
    low_path = path.lower()
    if any(hint in low_path for hint in _DOC_PATH_HINTS):
        score += 3
    if host.startswith(("docs.", "developer.", "learn.")) or ".readthedocs." in host:
        score += 2
    if len(item.get("snippet", "")) >= 40:
        score += 1
    title = item.get("title", "").lower()
    if any(word in title for word in ("教程", "文档", "tutorial", "documentation")):
        score += 1
    return score


def _rank_items(items: list[dict[str, str]]) -> list[dict[str, str]]:
    """按质量分排序；同分保持搜索引擎给出的原始顺序（稳定排序）。"""
    ordered = sorted(enumerate(items), key=lambda pair: (-_item_score(pair[1]), pair[0]))
    return [item for _, item in ordered]


def _bing_search(query: str, limit: int) -> list[dict[str, str]]:
    """解析 Bing 结果页（``li.b_algo``）。

    DuckDuckGo 在部分网络环境不可达（例如国内网络或公司代理），Bing 是更稳的
    兜底。这里只做一次请求，解析失败就返回空列表，由调用方决定是否报错。
    """

    url = "https://cn.bing.com/search?q=" + urllib.parse.quote_plus(query)
    html = _http_get(
        url,
        timeout=12.0,
        headers={"User-Agent": _BROWSER_UA, "Accept-Language": "zh-CN,zh;q=0.9"},
    )
    items: list[dict[str, str]] = []
    for block in _BING_ITEM.findall(html):
        match = _BING_TITLE.search(block)
        if match is None:
            continue
        snippet = _BING_SNIPPET.search(block)
        items.append(
            {
                "title": _strip_tags(match.group(2)),
                "url": _unescape(match.group(1)),
                "snippet": _strip_tags(snippet.group(1)) if snippet else "",
            }
        )
        if len(items) >= limit:
            break
    return items


async def web_search(query: str, *, limit: int = 5) -> dict[str, Any]:
    """搜索网页，返回 ``{"query", "items": [{"title","url","snippet"}]}``。

    先试 DuckDuckGo HTML 版；请求失败或解析不到结果时自动回落到 Bing。只做一次
    尝试序列，不重试：重试策略属于 steps 层（它知道幂等键与预算）。
    """
    if not query.strip():
        raise ValueError("query 不能为空")
    if limit < 1 or limit > 20:
        raise ValueError(f"limit 必须在 1..20 之间，收到 {limit}")
    candidate_limit = min(20, limit * 3)
    url = "https://html.duckduckgo.com/html/?q=" + urllib.parse.quote_plus(query)
    parser = _DuckDuckGoParser()
    try:
        parser.feed(_http_get(url))
        items = parser.items[:candidate_limit]
    except Exception:  # noqa: BLE001 - 兜底到 Bing；两者都失败才算失败
        items = []
    if not items:
        items = _bing_search(query, candidate_limit)
    if not items:
        raise RuntimeError(f"搜索 {query!r} 没有返回结果（DuckDuckGo 与 Bing 均失败）")
    return {"query": query, "items": _rank_items(items)[:limit]}


# ---- fetch_page -------------------------------------------------------------


class _TextExtractor(HTMLParser):
    """抽标题与正文：跳过 script/style/noscript，块级标签换行。"""

    _SKIP: ClassVar[frozenset[str]] = frozenset(
        {"script", "style", "noscript", "template", "svg"}
    )
    _BLOCK: ClassVar[frozenset[str]] = frozenset(
        {
            "p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6",
            "section", "article", "header", "footer", "table", "ul", "ol", "pre",
        }
    )

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title_parts: list[str] = []
        self.text_parts: list[str] = []
        self._skip_depth = 0
        self._in_title = False
        self._in_body = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._SKIP:
            self._skip_depth += 1
        elif tag == "title":
            self._in_title = True
        elif tag == "body":
            self._in_body = True
        elif tag in self._BLOCK:
            self.text_parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SKIP and self._skip_depth:
            self._skip_depth -= 1
        elif tag == "title":
            self._in_title = False
        elif tag == "body":
            self._in_body = False
        elif tag in self._BLOCK:
            self.text_parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth:
            return
        if self._in_title:
            self.title_parts.append(data)
        elif self._in_body:
            self.text_parts.append(data)


def _collapse(text: str) -> str:
    lines = [" ".join(line.split()) for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


_JS_FALLBACK_MARKERS = (
    "interactive scripts did not run",
    "javascript is disabled",
    "javascript must be enabled",
    "requires javascript",
    "enable javascript",
    "fallback because",
)


def _page_quality(title: str, text: str) -> tuple[bool, str | None]:
    """判断抓到的页面是否只是 JavaScript 兜底提示或近乎空白。

    ``urllib`` 不执行脚本，很多现代站点会返回 "请开启 JavaScript" 的占位页；
    这种页面正文看似有字，实际不可用，必须显式标出来，否则摘要会变成提示语。
    """
    sample = f"{title}\n{text[:2000]}".lower()
    for marker in _JS_FALLBACK_MARKERS:
        if marker in sample:
            return False, "页面疑似依赖 JavaScript，抓到的是兜底/提示页，正文可能不可用"
    if len(text.strip()) < 40:
        return False, "页面正文过短或为空，可能是脚本渲染页"
    return True, None


async def fetch_page(url: str) -> dict[str, Any]:
    """抓取网页并抽正文，返回 ``{"url", "title", "text"}``（正文截断到 2 万字符）。"""
    _validate_fetch_url(url)
    raw = _http_get(url)
    parser = _TextExtractor()
    parser.feed(raw)
    text = _collapse("\n".join(parser.text_parts))[:_MAX_PAGE_CHARS]
    title = " ".join("".join(parser.title_parts).split())
    usable, warning = _page_quality(title, text)
    return {
        "url": url,
        "title": title,
        "text": text,
        "usable": usable,
        "warning": warning,
    }


# ---- summarize --------------------------------------------------------------

_NAV_WORDS = frozenset(
    {
        "主题", "自动", "明亮", "黑暗", "上一主题", "下一主题", "导航", "索引", "模块",
        "上一页", "下一页", "当前页", "报告代码错误", "改进本页面", "显示源码",
        "显示翻译源", "更新日志", "skip to content", "menu", "close", "search",
        "donate", "登录", "注册", "目录", "首页",
    }
)


def _strip_page_chrome(text: str) -> str:
    """去掉文档站常见的导航行（主题切换、上一页/下一页、页脚链接等）。

    只在"整行很短且命中导航词"时删除，避免误伤正文句子；这是为抽取式摘要做的
    轻量清洗，不追求覆盖所有站点。
    """
    lines: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped in {"|", "»", "¶", "▲", "▼", "≡"}:
            continue
        low = stripped.lower()
        if len(stripped) <= 12 and any(word in low for word in _NAV_WORDS):
            continue
        lines.append(stripped)
    return " ".join(lines)


_SENTENCE_SPLIT = re.compile(r"(?<=[。！？!?；;])|(?<=[.])\s+")


async def summarize(text: str, *, max_chars: int = 800) -> dict[str, Any]:
    """抽取式摘要：按句取前若干句，直到接近 ``max_chars``。

    这是**确定性**实现，方便评测复现；它不会"理解"内容，质量上限有限，
    报告里应把它算作弱基线（docs/05 的诚实标注要求）。
    """
    if max_chars < 20 or max_chars > _MAX_PAGE_CHARS:
        raise ValueError(f"max_chars 必须在 20..{_MAX_PAGE_CHARS} 之间")
    cleaned = " ".join(_strip_page_chrome(text).split())
    if not cleaned:
        return {"summary": "", "truncated": False, "usable": False, "warning": "正文为空"}
    sentences = [s.strip() for s in _SENTENCE_SPLIT.split(cleaned) if s and s.strip()]
    kept = [s for s in sentences if not any(m in s.lower() for m in _JS_FALLBACK_MARKERS)]
    if not kept:
        return {
            "summary": "",
            "truncated": False,
            "usable": False,
            "warning": "正文只有脚本兜底提示或空行，没有可摘要的内容",
        }
    sentences = kept
    out: list[str] = []
    length = 0
    for sentence in sentences:
        if length + len(sentence) > max_chars and out:
            break
        out.append(sentence)
        length += len(sentence)
    summary = "".join(out) if out else cleaned[:max_chars]
    truncated = len(summary) < len(cleaned)
    return {"summary": summary[:max_chars], "truncated": truncated, "usable": True, "warning": None}


# ---- send_email -------------------------------------------------------------


def _outbox_dir() -> Path:
    return Path(os.getenv("ARV_OUTBOX_DIR", "./.data/outbox"))


def _email_external_id(
    to: str, subject: str, body: str, key: str = ""
) -> str:
    """确定性 Message-ID：同一封邮件重复调用得到同一个 id，外部系统据此去重。

    有幂等键时优先用键（键覆盖了 run/步骤/参数摘要）；没有键时用带长度边界的
    JSON 数组，而不是 ``a|b|c`` 直接拼接——否则 ``("a@b","x|y","z")`` 与
    ``("a@b|x","y","z")`` 会算出同一个 id。
    """
    material = key or json.dumps([to, subject, body], ensure_ascii=False, separators=(",", ":"))
    digest = hashlib.sha256(material.encode()).hexdigest()[:20]
    return f"mail_{digest}"


def _check_header(value: str, name: str) -> str:
    """拒绝邮件头注入：头字段里不允许 CR/LF。"""
    if "\r" in value or "\n" in value:
        raise ValueError(f"{name} 不能包含换行（防邮件头注入）")
    return value


async def send_email(
    to: str,
    body: str,
    *,
    subject: str = "Agent 结果",
    idempotency_key: str = "",
) -> dict[str, Any]:
    """**有副作用**：必须带幂等键调用，且默认需要审批。

    返回 ``{"external_id": ..., "deduped": bool, "mode": ...}``——``deduped=True``
    表示幂等表命中，这次并没有真的发信。崩溃恢复时这个字段会频繁出现，是审计的关键证据。

    没有配置 ``ARV_SMTP_HOST`` 时写本地 outbox（评测与演示用）；配置后走 SMTP。
    SMTP 正文用 ``EmailMessage`` 生成（自动 RFC 2047 编码主题、base64 编码 UTF-8
    正文），不再手工拼 ``Subject:``，因此中文主题不会触发 ``UnicodeEncodeError``。
    """
    _check_header(to, "收件人")
    _check_header(subject, "主题")
    if "@" not in to:
        raise ValueError(f"收件人不像邮箱：{to!r}")
    external_id = _email_external_id(to, subject, body, idempotency_key)
    host = os.getenv("ARV_SMTP_HOST", "")
    if host:
        port = int(os.getenv("ARV_SMTP_PORT", "25"))
        user = os.getenv("ARV_SMTP_USER", "")
        sender = user or "agent@example.invalid"
        message = EmailMessage(policy=SMTP_POLICY)
        message["Message-ID"] = f"<{external_id}@agent-runtime>"
        message["From"] = sender
        message["To"] = to
        message["Subject"] = subject
        message.set_content(body, subtype="plain", charset="utf-8")
        with smtplib.SMTP(host, port, timeout=15) as smtp:
            if os.getenv("ARV_SMTP_TLS") == "1":
                smtp.starttls()
            if user:
                smtp.login(user, os.getenv("ARV_SMTP_PASSWORD", ""))
            smtp.send_message(message)
        return {"external_id": external_id, "deduped": False, "mode": "smtp", "to": to}

    target = _outbox_dir()
    target.mkdir(parents=True, exist_ok=True)
    path = target / f"{external_id}.json"
    # 同一封邮件覆盖同一个文件：即使网关幂等表没来得及写，外部也不会出现两封信。
    path.write_text(
        json.dumps(
            {"to": to, "subject": subject, "body": body, "external_id": external_id},
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return {
        "external_id": external_id,
        "deduped": False,
        "mode": "outbox",
        "to": to,
        "path": str(path),
    }


#: 内置工具声明（name -> spec）。``requires_approval`` 是给 planner 的建议，最终是否审批由计划决定。
_SPECS: tuple[ToolSpec, ...] = (
    ToolSpec(
        "web_search",
        required=("query",),
        fn=web_search,
        description="搜索网页，返回标题/链接/摘要列表",
    ),
    ToolSpec(
        "fetch_page",
        required=("url",),
        fn=fetch_page,
        description="抓取网页正文（已去脚本与标签）",
    ),
    ToolSpec(
        "summarize",
        required=("text",),
        fn=summarize,
        description="对长文本做抽取式摘要",
    ),
    ToolSpec(
        "send_email",
        required=("to", "body"),
        side_effect=True,
        requires_approval=True,
        fn=send_email,
        description="发送邮件（有副作用，需审批）",
    ),
)

#: 对外的稳定入口：``name -> ToolSpec``，直接喂给 :class:`Gateway`。
BUILTIN_TOOLS: dict[str, ToolSpec] = {spec.name: spec for spec in _SPECS}

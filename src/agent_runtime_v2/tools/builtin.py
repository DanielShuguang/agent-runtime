"""内置工具集合。

工具实现本身很简单，价值在于它们都必须经由 :class:`~agent_runtime_v2.tools.gateway.Gateway`
调用——工具函数这里只写"纯执行"，不含重试、审计、权限。

默认后端全部**离线可用**（标准库、无第三方依赖）：
- ``web_search``：DuckDuckGo HTML 版；失败即报错，不静默返回空列表；
- ``fetch_page``：urllib + HTMLParser 抽正文；
- ``summarize``：抽取式摘要（确定性、可复现），真模型摘要留给 planner/LLM 层；
- ``send_email``：有 SMTP 配置走 SMTP，否则写本地 outbox 文件（评测与演示用）。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import smtplib
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, ClassVar

from .gateway import ToolSpec

#: 搜索结果与网页抓取的默认 UA。没有 UA 时部分站点直接 403。
_USER_AGENT = "Mozilla/5.0 (compatible; agent-runtime-v2/0.1; +https://example.invalid)"
_MAX_PAGE_CHARS = 20_000


def _http_get(url: str, *, timeout: float = 15.0) -> str:
    """HTTP GET 并解码为文本。测试通过 monkeypatch 这个函数来离线。"""
    request = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        raw = response.read()
        charset = response.headers.get_content_charset() or "utf-8"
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


async def web_search(query: str, *, limit: int = 5) -> dict[str, Any]:
    """搜索网页，返回 ``{"query", "items": [{"title","url","snippet"}]}``。

    只做一次 HTTP 请求，不重试：重试策略属于 steps 层（它知道幂等键与预算）。
    """
    if not query.strip():
        raise ValueError("query 不能为空")
    if limit < 1 or limit > 20:
        raise ValueError(f"limit 必须在 1..20 之间，收到 {limit}")
    url = "https://html.duckduckgo.com/html/?q=" + urllib.parse.quote_plus(query)
    parser = _DuckDuckGoParser()
    parser.feed(_http_get(url))
    return {"query": query, "items": parser.items[:limit]}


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


async def fetch_page(url: str) -> dict[str, Any]:
    """抓取网页并抽正文，返回 ``{"url", "title", "text"}``（正文截断到 2 万字符）。"""
    scheme = urllib.parse.urlparse(url).scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"只允许 http/https URL，收到 {scheme or '<empty>'}")
    raw = _http_get(url)
    parser = _TextExtractor()
    parser.feed(raw)
    text = _collapse("\n".join(parser.text_parts))[:_MAX_PAGE_CHARS]
    return {
        "url": url,
        "title": " ".join("".join(parser.title_parts).split()),
        "text": text,
    }


# ---- summarize --------------------------------------------------------------

_SENTENCE_SPLIT = re.compile(r"(?<=[。！？!?；;])|(?<=[.])\s+")


async def summarize(text: str, *, max_chars: int = 800) -> dict[str, Any]:
    """抽取式摘要：按句取前若干句，直到接近 ``max_chars``。

    这是**确定性**实现，方便评测复现；它不会"理解"内容，质量上限有限，
    报告里应把它算作弱基线（docs/05 的诚实标注要求）。
    """
    if max_chars < 20 or max_chars > _MAX_PAGE_CHARS:
        raise ValueError(f"max_chars 必须在 20..{_MAX_PAGE_CHARS} 之间")
    cleaned = " ".join(text.split())
    if not cleaned:
        return {"summary": "", "truncated": False}
    sentences = [s.strip() for s in _SENTENCE_SPLIT.split(cleaned) if s and s.strip()]
    out: list[str] = []
    length = 0
    for sentence in sentences:
        if length + len(sentence) > max_chars and out:
            break
        out.append(sentence)
        length += len(sentence)
    summary = "".join(out) if out else cleaned[:max_chars]
    truncated = len(summary) < len(cleaned)
    return {"summary": summary[:max_chars], "truncated": truncated}


# ---- send_email -------------------------------------------------------------


def _outbox_dir() -> Path:
    return Path(os.getenv("ARV2_OUTBOX_DIR", "./.data/outbox"))


def _email_external_id(to: str, subject: str, body: str) -> str:
    """确定性 Message-ID：同一封邮件重复调用得到同一个 id，外部系统据此去重。"""
    digest = hashlib.sha256(f"{to}|{subject}|{body}".encode()).hexdigest()[:20]
    return f"mail_{digest}"


async def send_email(to: str, body: str, *, subject: str = "Agent 结果") -> dict[str, Any]:
    """**有副作用**：必须带幂等键调用，且默认需要审批。

    返回 ``{"external_id": ..., "deduped": bool, "mode": ...}``——``deduped=True`` 表示幂等表命中，
    这次并没有真的发信。崩溃恢复时这个字段会频繁出现，是审计的关键证据。

    没有配置 ``ARV2_SMTP_HOST`` 时写本地 outbox（评测与演示用）；配置后走 SMTP。
    """
    if "@" not in to:
        raise ValueError(f"收件人不像邮箱：{to!r}")
    external_id = _email_external_id(to, subject, body)
    host = os.getenv("ARV2_SMTP_HOST", "")
    if host:
        port = int(os.getenv("ARV2_SMTP_PORT", "25"))
        with smtplib.SMTP(host, port, timeout=15) as smtp:
            if os.getenv("ARV2_SMTP_TLS") == "1":
                smtp.starttls()
            user = os.getenv("ARV2_SMTP_USER", "")
            if user:
                smtp.login(user, os.getenv("ARV2_SMTP_PASSWORD", ""))
            message = f"Message-ID: <{external_id}@agent-runtime-v2>\r\nSubject: {subject}\r\n\r\n{body}"
            smtp.sendmail(user or "agent@example.invalid", [to], message)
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

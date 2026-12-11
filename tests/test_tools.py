"""工具网关、内置工具与权限模型的单元测试。

所有网络访问都被 monkeypatch 掉：测试必须离线可跑（docs/05 可复现性要求）。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from agent_runtime.audit.db import Database
from agent_runtime.audit.side_effects import SideEffectStore
from agent_runtime.tools import builtin
from agent_runtime.tools.gateway import Gateway, ToolError, ToolSpec, call_key
from agent_runtime.tools.permissions import (
    READ_ONLY_TOOLS,
    Role,
    User,
    UserRegistry,
    tool_policy_snapshot,
)


def _gateway(*specs: ToolSpec, allowed: set[str] | None = None, side_effects=None) -> Gateway:
    tools = {spec.name: spec for spec in specs}
    return Gateway(
        tools,
        allowed=frozenset(allowed if allowed is not None else tools),
        user_id="u1",
        org_id="org1",
        side_effects=side_effects,
        timeout_s=1.0,
    )


# ---- 网关 -------------------------------------------------------------------


def test_call_key_is_deterministic_and_sensitive() -> None:
    a = call_key("run1", "s1", "web_search", {"query": "x"})
    b = call_key("run1", "s1", "web_search", {"query": "x"})
    c = call_key("run1", "s1", "web_search", {"query": "y"})
    assert a == b and a != c
    assert a.startswith("call_") and len(a) == len("call_") + 24


def test_whitelist_and_unknown_tool_are_denied() -> None:
    async def fn(**_):
        return {"ok": True}

    gw = _gateway(ToolSpec("a", required=(), fn=fn), allowed={"a"})

    async def main() -> None:
        await gw.invoke("a", {}, idempotency_key="k1")
        with pytest.raises(PermissionError, match="未知工具"):
            await gw.invoke("missing", {}, idempotency_key="k2")

    asyncio.run(main())


def test_denied_tool_is_permission_error() -> None:
    async def fn(**_):
        return {}

    gw = _gateway(ToolSpec("a", fn=fn), allowed=set())

    async def main() -> None:
        with pytest.raises(PermissionError, match="无权"):
            await gw.invoke("a", {}, idempotency_key="k")

    asyncio.run(main())


def test_missing_args_rejected_before_fn() -> None:
    calls: list[int] = []

    async def fn(**_):
        calls.append(1)
        return {}

    gw = _gateway(ToolSpec("a", required=("x",), fn=fn))

    async def main() -> None:
        with pytest.raises(ValueError, match="缺少必需参数"):
            await gw.invoke("a", {}, idempotency_key="k")

    asyncio.run(main())
    assert calls == []


def test_timeout_and_error_carry_idempotency_key() -> None:
    async def slow(**_):
        await asyncio.sleep(0.2)
        return {}

    async def boom(**_):
        raise ValueError("内部炸了")

    gw = _gateway(ToolSpec("slow", fn=slow), ToolSpec("boom", fn=boom))
    gw.timeout_s = 0.05

    async def main() -> None:
        with pytest.raises(ToolError) as one:
            await gw.invoke("slow", {}, idempotency_key="key-slow")
        assert one.value.idempotency_key == "key-slow"
        assert "未返回" in str(one.value)
        with pytest.raises(ToolError) as two:
            await gw.invoke("boom", {}, idempotency_key="key-boom")
        assert "ValueError" in str(two.value)
        assert two.value.idempotency_key == "key-boom"

    asyncio.run(main())


def test_side_effect_dedupe_returns_stored_result(tmp_path: Path) -> None:
    db = Database(f"sqlite:///{tmp_path / 't.db'}")
    store = SideEffectStore(db)
    calls: list[int] = []

    async def mail(**_):
        calls.append(1)
        return {"external_id": "mail_1", "deduped": False}

    gw = _gateway(ToolSpec("mail", side_effect=True, fn=mail), side_effects=store)

    async def main() -> None:
        first = await gw.invoke("mail", {}, idempotency_key="k")
        second = await gw.invoke("mail", {}, idempotency_key="k")
        assert first["deduped"] is False
        assert second["deduped"] is True
        assert second["external_id"] == "mail_1"

    asyncio.run(main())
    assert len(calls) == 1
    assert store.count() == 1
    db.close()


# ---- 内置工具 ---------------------------------------------------------------

_DDG_HTML = """
<html><body>
<div class="result">
  <a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fa">标题 A</a>
  <a class="result__snippet">摘要 A</a>
</div>
</body></html>
"""

_PAGE_HTML = """
<html><head><title>页面标题</title><style>.x{}</style></head>
<body><script>alert(1)</script><h1>大标题</h1><p>正文第一段。</p><p>正文第二段。</p></body></html>
"""


def test_web_search_parses_and_decodes(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    def fake_get(url: str, *, timeout: float = 15.0) -> str:
        seen.append(url)
        return _DDG_HTML

    monkeypatch.setattr(builtin, "_http_get", fake_get)
    out = asyncio.run(builtin.web_search("测试 查询"))
    assert out["query"] == "测试 查询"
    assert out["items"] == [
        {"title": "标题 A", "url": "https://example.com/a", "snippet": "摘要 A"}
    ]
    assert "html.duckduckgo.com" in seen[0]
    assert "%E6%B5%8B%E8%AF%95" in seen[0]


def test_web_search_rejects_bad_limit_and_empty_query() -> None:
    with pytest.raises(ValueError, match="不能为空"):
        asyncio.run(builtin.web_search("  "))
    with pytest.raises(ValueError, match="limit"):
        asyncio.run(builtin.web_search("x", limit=0))


def test_fetch_page_extracts_text(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(builtin, "_http_get", lambda url, timeout=15.0: _PAGE_HTML)
    out = asyncio.run(builtin.fetch_page("https://example.com/x"))
    assert out["title"] == "页面标题"
    assert "正文第一段" in out["text"] and "正文第二段" in out["text"]
    assert "alert" not in out["text"]
    assert ".x{}" not in out["text"]


def test_fetch_page_rejects_non_http() -> None:
    with pytest.raises(ValueError, match="http"):
        asyncio.run(builtin.fetch_page("file:///etc/passwd"))


def test_summarize_is_extractive_and_truncates() -> None:
    text = "第一句。" * 50
    out = asyncio.run(builtin.summarize(text, max_chars=100))
    assert 0 < len(out["summary"]) <= 100
    assert out["truncated"] is True
    assert asyncio.run(builtin.summarize(""))["summary"] == ""


def test_send_email_writes_deterministic_outbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ARV_SMTP_HOST", raising=False)
    monkeypatch.setenv("ARV_OUTBOX_DIR", str(tmp_path))
    first = asyncio.run(builtin.send_email("a@example.com", "正文", subject="S"))
    second = asyncio.run(builtin.send_email("a@example.com", "正文", subject="S"))
    assert first["external_id"] == second["external_id"]
    assert first["mode"] == "outbox"
    path = Path(first["path"])
    assert path.exists()
    body = json.loads(path.read_text(encoding="utf-8"))
    assert body["to"] == "a@example.com" and body["subject"] == "S"
    with pytest.raises(ValueError, match="邮箱"):
        asyncio.run(builtin.send_email("not-an-email", "x"))


def test_builtin_tools_registry() -> None:
    assert set(builtin.BUILTIN_TOOLS) == {
        "web_search",
        "fetch_page",
        "summarize",
        "send_email",
    }
    assert builtin.BUILTIN_TOOLS["send_email"].side_effect is True
    assert builtin.BUILTIN_TOOLS["send_email"].requires_approval is True


# ---- 权限 -------------------------------------------------------------------


def _registry() -> tuple[UserRegistry, str, str]:
    registry = UserRegistry()
    alice = User("alice", "org1", Role.ADMIN)
    bob = User("bob", "org1", Role.OPERATOR)
    carol = User("carol", "org2", Role.OPERATOR)
    token_a = registry.add_user(alice)
    token_b = registry.add_user(bob)
    registry.add_user(carol)
    return registry, token_a, token_b


def test_permissions_role_tool_sets() -> None:
    registry, token_a, token_b = _registry()
    alice = registry.authenticate(token_a)
    bob = registry.authenticate(token_b)
    assert alice is not None and bob is not None
    available = {"web_search", "fetch_page", "summarize", "send_email", "mcp__s__t"}
    assert registry.allowed_tools(alice, available=available) == frozenset(available)
    assert registry.allowed_tools(bob, available=available) == frozenset(
        READ_ONLY_TOOLS | {"send_email"}
    )
    assert registry.allowed_tools(bob) >= READ_ONLY_TOOLS


def test_permissions_token_storage_and_auth() -> None:
    registry, token_a, _ = _registry()
    assert token_a not in registry._token_hashes.values()
    assert registry.authenticate("wrong") is None
    assert registry.authenticate("") is None
    assert registry.authenticate(token_a).id == "alice"  # type: ignore[union-attr]


def test_permissions_org_and_approval() -> None:
    registry, token_a, token_b = _registry()
    alice = registry.authenticate(token_a)
    bob = registry.authenticate(token_b)
    carol = registry.get("carol")
    assert alice and bob and carol
    registry.require_same_org(alice, "org1")
    with pytest.raises(PermissionError):
        registry.require_same_org(carol, "org1")
    assert registry.can_approve(bob) is True
    viewer = User("dave", "org1", Role.VIEWER)
    registry.add_user(viewer)
    assert registry.can_approve(viewer) is False


def test_permissions_extra_and_denied() -> None:
    registry = UserRegistry()
    user = User("u", "org1", Role.VIEWER)
    token = registry.add_user(user, extra_tools={"send_email"}, denied_tools={"fetch_page"})
    authed = registry.authenticate(token)
    assert authed
    allowed = registry.allowed_tools(authed, available={"web_search", "fetch_page", "send_email"})
    assert allowed == {"web_search", "send_email"}
    assert "viewer" in tool_policy_snapshot(registry)

# ---- 结果质量改进 -----------------------------------------------------------

_RANKED_DDG_HTML = """
<html><body>
<div class="result">
  <a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fwww.example.com%2F">示例站点首页</a>
  <a class="result__snippet">这是站点首页，通常依赖 JavaScript 渲染。</a>
</div>
<div class="result">
  <a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fdocs.example.com%2Ftutorial%2Fintro">入门教程</a>
  <a class="result__snippet">文档页正文，静态 HTML，适合直接抓取和摘要。</a>
</div>
<div class="result">
  <a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fblog.example.com%2Fpost%2F1">博客文章</a>
  <a class="result__snippet">一篇博客。</a>
</div>
</body></html>
"""


def test_web_search_prefers_documentation_over_homepage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(builtin, "_http_get", lambda url, timeout=15.0: _RANKED_DDG_HTML)
    out = asyncio.run(builtin.web_search("示例", limit=3))
    urls = [item["url"] for item in out["items"]]
    assert urls == [
        "https://docs.example.com/tutorial/intro",
        "https://blog.example.com/post/1",
        "https://www.example.com/",
    ]


def test_fetch_page_flags_javascript_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    fallback = (
        "<html><head><title>Fallback</title></head><body>"
        "<p>This page displays a fallback because interactive scripts did not run.</p>"
        "</body></html>"
    )
    monkeypatch.setattr(builtin, "_http_get", lambda url, timeout=15.0: fallback)
    out = asyncio.run(builtin.fetch_page("https://example.com/home"))
    assert out["usable"] is False
    assert "JavaScript" in out["warning"]


def test_summarize_skips_javascript_fallback_sentences() -> None:
    text = (
        "This page displays a fallback because interactive scripts did not run. "
        "真正的正文在这里，介绍 Python 教程的入口和安装方式。"
    )
    out = asyncio.run(builtin.summarize(text))
    assert out["usable"] is True
    assert "fallback" not in out["summary"].lower()
    assert "真正的正文" in out["summary"]

    only_fallback = asyncio.run(builtin.summarize("This page displays a fallback because scripts did not run."))
    assert only_fallback["usable"] is False
    assert only_fallback["summary"] == ""

def test_summarize_strips_documentation_navigation() -> None:
    text = (
        "主题\n自动\n明亮\n黑暗\n上一主题\n下一主题\n导航\n索引\n模块\n"
        "Python 教程\n本教程面向新入门 Python 的程序员，介绍语言的基本概念。"
    )
    out = asyncio.run(builtin.summarize(text))
    assert "自动 明亮" not in out["summary"]
    assert "本教程面向新入门" in out["summary"]

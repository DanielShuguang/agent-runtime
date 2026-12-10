"""内置工具集合（骨架）。

工具实现本身很简单，价值在于它们都必须经由 :class:`~agent_runtime_v2.tools.gateway.Gateway`
调用——工具函数这里只写"纯执行"，不含重试、审计、权限。
"""

from __future__ import annotations

from typing import Any

from .gateway import ToolSpec


async def web_search(query: str, *, limit: int = 5) -> dict[str, Any]:
    """TODO(M2): 接真实搜索（Bing/Exa/自建）。返回 ``{"items": [{"title","url","snippet"}]}``。"""
    raise NotImplementedError("M2：web_search 待接入真实后端")


async def fetch_page(url: str) -> dict[str, Any]:
    """TODO(M2): 抓取并清洗正文。返回 ``{"text": ...}``。"""
    raise NotImplementedError("M2：fetch_page 待接入真实后端")


async def summarize(text: str, *, max_chars: int = 800) -> dict[str, Any]:
    """TODO(M1): 走模型摘要（这里会给评测带来额外 token，报告里要单列）。"""
    raise NotImplementedError("M1：summarize 待接入模型")


async def send_email(to: str, body: str, *, subject: str = "Agent 结果") -> dict[str, Any]:
    """**有副作用**：必须带幂等键调用，且默认需要审批。

    返回 ``{"external_id": ..., "deduped": bool}``——``deduped=True`` 表示幂等表命中，
    这次并没有真的发信。崩溃恢复时这个字段会频繁出现，是审计的关键证据。
    """
    raise NotImplementedError("M2：send_email 待接入 SMTP/邮件 API（测试用假实现）")


#: 内置工具声明。``requires_approval`` 由计划（planner）决定，不在这里写死。
BUILTIN_TOOLS: tuple[ToolSpec, ...] = (
    ToolSpec("web_search", required=("query",), fn=web_search),
    ToolSpec("fetch_page", required=("url",), fn=fetch_page),
    ToolSpec("summarize", required=("text",), fn=summarize),
    ToolSpec("send_email", required=("to", "body"), side_effect=True, fn=send_email),
)

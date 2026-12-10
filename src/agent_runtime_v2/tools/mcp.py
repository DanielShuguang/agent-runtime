"""MCP 客户端适配：把外部 MCP server 的工具接进统一网关。

做法（第 2 条需求）：**不硬编码工具清单**——启动时向 server 拉 ``tools/list``，
逐个包装成 :class:`~agent_runtime_v2.tools.gateway.ToolSpec` 注册进网关。
这样新增工具不需要改运行时代码，网关的白名单与幂等逻辑自动覆盖它们。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol


class MCPClient(Protocol):
    """MCP 传输层契约（stdio / http 都实现它）。"""

    async def list_tools(self) -> list[dict[str, Any]]: ...

    async def call_tool(self, name: str, arguments: Mapping[str, Any]) -> Any: ...

    async def close(self) -> None: ...


@dataclass(slots=True)
class MCPToolAdapter:
    """把 MCP 工具包装成网关可注册的形式。

    TODO(M2) 实现要点：
      1. ``spec.name`` 加前缀 ``mcp__<server>__<tool>``，避免与内置工具命名冲突；
      2. ``required`` 从 MCP 的 ``inputSchema.required`` 映射，不要手抄；
      3. ``side_effect`` 无法从 schema 推断——**默认按 True 处理**（宁可多审批，不可静默副作用）；
      4. 超时与重试由 steps 层控制，适配器不自己做重试（否则会破坏幂等判定的时序）。
    """

    server_name: str
    client: MCPClient

    async def discover(self) -> list[Any]:
        raise NotImplementedError("M2：MCP 工具发现待实现")

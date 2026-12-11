"""能力层：统一工具出口。

**红线**（docs/01）：任何模块都不允许绕过 :class:`Gateway` 直接调用工具。
它是副作用唯一的出口，也是权限与幂等的唯一落点。
"""

from .gateway import Gateway, ToolSpec, call_key
from .mcp import MCPClient, MCPToolAdapter

__all__ = ["Gateway", "MCPClient", "MCPToolAdapter", "ToolSpec", "call_key"]

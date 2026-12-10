"""用真实的 MCP server 冒烟：npx @modelcontextprotocol/server-everything。

用途：替掉测试里的假 server，验证 StdioMCPClient 的握手、tools/list 与 tools/call
在真实 JSON-RPC 实现上也能工作。只读调用（echo / add），不产生外部副作用。
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_runtime_v2.tools.mcp import MCPToolAdapter, StdioMCPClient


async def main() -> int:
    client = StdioMCPClient(
        ["npx.cmd", "-y", "@modelcontextprotocol/server-everything"],
        timeout_s=120.0,
    )
    try:
        adapter = MCPToolAdapter("everything", client)
        specs = await adapter.discover()
        names = [spec.name for spec in specs]
        print(f"发现工具 {len(specs)} 个：")
        for name in names[:12]:
            print(f"  - {name}")

        echo = next((s for s in specs if s.name.endswith("__echo")), None)
        if echo is None:
            print("!! 没有找到 echo 工具")
            return 1
        required = {key: "MCP 真实 server 冒烟" for key in echo.required}
        result = await echo.fn(**required)
        print("echo 结果：", json.dumps(result, ensure_ascii=False)[:300])

        add = next((s for s in specs if s.name.endswith("__add")), None)
        if add is not None and {"a", "b"} <= set(add.required):
            summed = await add.fn(a=19, b=23)
            print("add(19,23) =", json.dumps(summed, ensure_ascii=False)[:200])
        return 0
    finally:
        await client.close()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))

"""测试用的最小 MCP stdio server（行分隔 JSON-RPC 2.0）。

只实现测试需要的三种方法：

- ``initialize``：返回固定协议版本与 serverInfo；
- ``tools/list``：返回两个工具（``echo`` 带 required 的 query，``ping`` 无参数）；
- ``tools/call``：返回 ``{"content": [...]}``；``--fail`` 时返回 ``isError``。

另有 ``--ignore-call``：对 ``tools/call`` 不回复，用于验证客户端超时。
通过 ``sys.executable`` 启动，不访问网络、不依赖任何第三方库。
"""

from __future__ import annotations

import json
import sys
from typing import Any

TOOLS: list[dict[str, Any]] = [
    {
        "name": "echo",
        "description": "回显 query 参数",
        "inputSchema": {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
    },
    {
        "name": "ping",
        "description": "无参数示例工具",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def _handle(message: dict[str, Any], *, fail: bool, ignore_call: bool) -> dict[str, Any] | None:
    """处理一条 JSON-RPC 消息；通知（无 id）返回 None。"""
    request_id = message.get("id")
    if request_id is None:
        return None
    method = message.get("method")
    params = message.get("params")
    arguments = params.get("arguments") if isinstance(params, dict) else None
    arguments = arguments if isinstance(arguments, dict) else {}

    if method == "initialize":
        result: dict[str, Any] = {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "serverInfo": {"name": "stub"},
        }
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        if ignore_call:
            return None
        name = params.get("name") if isinstance(params, dict) else None
        if fail:
            result = {
                "content": [{"type": "text", "text": "stub 故意失败"}],
                "isError": True,
            }
        elif name == "echo":
            result = {"content": [{"type": "text", "text": f"echo:{arguments.get('query', '')}"}]}
        elif name == "ping":
            result = {"content": [{"type": "text", "text": "pong"}]}
        else:
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": -32602, "message": f"未知工具：{name}"},
            }
    else:
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": -32601, "message": f"未知方法：{method}"},
        }
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def main(argv: list[str]) -> int:
    fail = "--fail" in argv
    ignore_call = "--ignore-call" in argv
    for stream in (sys.stdin, sys.stdout):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):  # 被重定向成不支持 reconfigure 的流
            pass
    for line in sys.stdin:
        stripped = line.strip()
        if not stripped:
            continue
        try:
            message = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if not isinstance(message, dict):
            continue
        response = _handle(message, fail=fail, ignore_call=ignore_call)
        if response is not None:
            sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

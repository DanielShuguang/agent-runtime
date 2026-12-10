"""MCP 适配层测试：stdio 真实子进程 + HTTP 本地假 server + 内存 fake client。

项目没有安装 pytest-asyncio，所以 async 场景统一用 ``asyncio.run`` 包一层，
并加 20s 上限防止 stdio 测试挂死。所有 server 都只监听 127.0.0.1，不访问外网。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import sys
import threading
from collections.abc import Coroutine, Iterator, Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, TypeVar

import pytest

from agent_runtime_v2.tools.mcp import (
    HttpMCPClient,
    MCPToolAdapter,
    StdioMCPClient,
    discover_servers,
)

T = TypeVar("T")

STUB_SERVER = str(Path(__file__).with_name("mcp_stub_server.py"))


def _run(coro: Coroutine[Any, Any, T], timeout: float = 20.0) -> T:
    """跑一个 async 场景，整体超时避免子进程/网络测试挂死。"""

    async def _main() -> T:
        return await asyncio.wait_for(coro, timeout=timeout)

    return asyncio.run(_main())


def _stdio_client(*extra_args: str, timeout_s: float = 10.0) -> StdioMCPClient:
    return StdioMCPClient([sys.executable, STUB_SERVER, *extra_args], timeout_s=timeout_s)


# ---- stdio 传输（真实子进程） -------------------------------------------------


def test_stdio_discover_wraps_tools() -> None:
    async def scenario() -> None:
        client = _stdio_client()
        try:
            specs = await MCPToolAdapter("stub", client).discover()
            assert [spec.name for spec in specs] == ["mcp__stub__echo", "mcp__stub__ping"]
            echo, ping = specs
            assert echo.required == ("query",)
            assert ping.required == ()
            assert all(spec.side_effect is True for spec in specs)
            assert all(spec.fn is not None for spec in specs)
        finally:
            await client.close()

    _run(scenario())


def test_stdio_call_tool_returns_content() -> None:
    async def scenario() -> None:
        client = _stdio_client()
        try:
            assert await client.call_tool("echo", {"query": "你好"}) == [
                {"type": "text", "text": "echo:你好"}
            ]
            assert await client.call_tool("ping", {}) == [{"type": "text", "text": "pong"}]
        finally:
            await client.close()

    _run(scenario())


def test_stdio_close_reaps_process() -> None:
    async def scenario() -> None:
        client = _stdio_client()
        await client.list_tools()
        proc = client._proc  # 访问私有字段只为断言进程确实被回收
        assert proc is not None and proc.returncode is None
        await client.close()
        assert proc.returncode is not None

    _run(scenario())


def test_stdio_tool_error_raises() -> None:
    async def scenario() -> None:
        client = _stdio_client("--fail")
        try:
            with pytest.raises(RuntimeError) as excinfo:
                await client.call_tool("echo", {"query": "x"})
            assert "执行失败" in str(excinfo.value)
            assert "stub 故意失败" in str(excinfo.value)
        finally:
            await client.close()

    _run(scenario())


def test_stdio_timeout_raises_runtime_error() -> None:
    async def scenario() -> None:
        # --ignore-call 让 tools/call 永远不回包；initialize 与 tools/list 仍正常。
        client = _stdio_client("--ignore-call", timeout_s=1.0)
        try:
            with pytest.raises(RuntimeError, match="MCP 超时"):
                await client.call_tool("ping", {})
        finally:
            await client.close()

    _run(scenario())


# ---- fake client：命名、required、闭包、并发发现 ---------------------------------


class FakeMCPClient:
    """实现 MCPClient 的内存替身，用来覆盖纯逻辑分支。"""

    def __init__(self, tools: list[dict[str, Any]], *, fail: bool = False) -> None:
        self._tools = tools
        self._fail = fail
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.closed = False

    async def list_tools(self) -> list[dict[str, Any]]:
        if self._fail:
            raise RuntimeError("连接失败")
        return self._tools

    async def call_tool(self, name: str, arguments: Mapping[str, Any]) -> Any:
        self.calls.append((name, dict(arguments)))
        return [{"type": "text", "text": f"{name}:{arguments.get('query', '')}"}]

    async def close(self) -> None:
        self.closed = True


def _tool(
    name: str,
    *,
    required: list[Any] | None = None,
    properties: dict[str, Any] | None = None,
    description: str | None = None,
) -> dict[str, Any]:
    schema: dict[str, Any] = {"type": "object"}
    if properties is not None:
        schema["properties"] = properties
    if required is not None:
        schema["required"] = required
    tool: dict[str, Any] = {"name": name, "inputSchema": schema}
    if description is not None:
        tool["description"] = description
    return tool


def test_discover_sanitizes_illegal_names() -> None:
    async def scenario() -> None:
        client = FakeMCPClient([_tool("read/file!"), _tool("a.b-c_d")])
        specs = await MCPToolAdapter("srv 1", client).discover()
        assert [spec.name for spec in specs] == ["mcp__srv_1__read_file_", "mcp__srv_1__a.b-c_d"]

    _run(scenario())


def test_discover_rejects_duplicate_names() -> None:
    async def scenario() -> None:
        client = FakeMCPClient([_tool("a/b"), _tool("a b")])
        with pytest.raises(ValueError, match="重名"):
            await MCPToolAdapter("srv", client).discover()

    _run(scenario())


def test_discover_side_effect_and_docstring() -> None:
    async def scenario() -> None:
        client = FakeMCPClient([_tool("echo", description="回显 query 参数")])
        specs = await MCPToolAdapter("srv", client).discover()
        assert specs[0].side_effect is True
        assert specs[0].fn is not None
        assert specs[0].fn.__doc__ == "回显 query 参数"

        # 没有 description 时也要有可读的兜底 docstring。
        fallback = await MCPToolAdapter("srv", FakeMCPClient([_tool("bare")])).discover()
        assert fallback[0].fn is not None
        assert "bare" in (fallback[0].fn.__doc__ or "")

    _run(scenario())


def test_discover_filters_required_to_properties() -> None:
    async def scenario() -> None:
        client = FakeMCPClient(
            [
                _tool(
                    "search",
                    required=["query", "ghost", 7],
                    properties={"query": {"type": "string"}},
                ),
                _tool("noargs"),
            ]
        )
        specs = await MCPToolAdapter("srv", client).discover()
        assert specs[0].required == ("query",)
        assert specs[1].required == ()

    _run(scenario())


def test_discover_binds_tool_name_per_closure() -> None:
    async def scenario() -> None:
        client = FakeMCPClient([_tool("alpha"), _tool("beta")])
        specs = await MCPToolAdapter("srv", client).discover()
        assert specs[1].fn is not None
        await specs[1].fn(query="x")
        assert client.calls == [("beta", {"query": "x"})]

    _run(scenario())


def test_discover_servers_partial_failure() -> None:
    async def scenario() -> None:
        good = FakeMCPClient([_tool("echo")])
        bad = FakeMCPClient([], fail=True)
        specs, errors = await discover_servers(
            [MCPToolAdapter("good", good), MCPToolAdapter("bad", bad)]
        )
        assert [spec.name for spec in specs] == ["mcp__good__echo"]
        assert len(errors) == 1
        assert "bad" in errors[0] and "失败" in errors[0] and "连接失败" in errors[0]

    _run(scenario())


def test_discover_servers_keeps_first_on_conflict() -> None:
    async def scenario() -> None:
        first = FakeMCPClient([_tool("echo")])
        second = FakeMCPClient([_tool("echo")])
        specs, errors = await discover_servers(
            [MCPToolAdapter("dup", first), MCPToolAdapter("dup", second)]
        )
        assert [spec.name for spec in specs] == ["mcp__dup__echo"]
        assert len(errors) == 1 and "冲突" in errors[0]

    _run(scenario())


# ---- HTTP 传输（本地 ThreadingHTTPServer 假 endpoint） -------------------------


class _MCPHandler(BaseHTTPRequestHandler):
    """最小 HTTP MCP endpoint：initialize / tools/list（SSE）/ tools/call。"""

    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        pass  # 测试不打印访问日志

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        payload = json.loads(raw.decode("utf-8"))
        server = self.server
        server.requests.append(  # type: ignore[attr-defined]
            (
                self.path,
                {key.lower(): value for key, value in self.headers.items()},
                payload,
            )
        )

        if self.path == "/error":
            body = b"upstream boom"
            self.send_response(500)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if "id" not in payload:  # notifications/initialized
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        method = payload.get("method")
        params = payload.get("params") if isinstance(payload.get("params"), dict) else {}
        if method == "initialize":
            response: dict[str, Any] = {
                "jsonrpc": "2.0",
                "id": payload["id"],
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "serverInfo": {"name": "http-stub"},
                },
            }
        elif method == "tools/list":
            response = {
                "jsonrpc": "2.0",
                "id": payload["id"],
                "result": {
                    "tools": [
                        {
                            "name": "echo",
                            "description": "HTTP 回显",
                            "inputSchema": {
                                "type": "object",
                                "properties": {"query": {"type": "string"}},
                                "required": ["query"],
                            },
                        }
                    ]
                },
            }
        elif method == "tools/call":
            arguments = params.get("arguments") if isinstance(params, dict) else {}
            response = {
                "jsonrpc": "2.0",
                "id": payload["id"],
                "result": {
                    "content": [
                        {"type": "text", "text": f"http:{arguments.get('query', '')}"}
                    ]
                },
            }
        else:
            response = {
                "jsonrpc": "2.0",
                "id": payload["id"],
                "error": {"code": -32601, "message": f"未知方法：{method}"},
            }

        if method == "tools/list":
            # 先来一条通知、再来真响应：客户端应取最后一个 data JSON。
            sse = (
                'data: {"jsonrpc":"2.0","method":"notifications/progress","params":{}}\n\n'
                + "data: "
                + json.dumps(response, ensure_ascii=False)
                + "\n\n"
            )
            body = sse.encode("utf-8")
            content_type = "text/event-stream; charset=utf-8"
        else:
            body = json.dumps(response, ensure_ascii=False).encode("utf-8")
            content_type = "application/json"
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@contextlib.contextmanager
def _http_mcp_server() -> Iterator[tuple[str, ThreadingHTTPServer]]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _MCPHandler)
    server.daemon_threads = True
    server.requests = []  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address[:2]
        yield f"http://{host}:{port}", server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_http_list_tools_and_call_tool() -> None:
    with _http_mcp_server() as (url, server):
        async def scenario() -> None:
            client = HttpMCPClient(url, timeout_s=5.0)
            try:
                adapter = MCPToolAdapter("http", client)
                specs = await adapter.discover()
                assert [spec.name for spec in specs] == ["mcp__http__echo"]
                assert specs[0].required == ("query",)
                assert specs[0].fn is not None
                assert await specs[0].fn(query="abc") == [{"type": "text", "text": "http:abc"}]
            finally:
                await client.close()

        _run(scenario())

        requests = server.requests  # type: ignore[attr-defined]
        methods = [entry[2].get("method") for entry in requests]
        assert methods[0] == "initialize"
        assert "notifications/initialized" in methods
        assert "tools/list" in methods and "tools/call" in methods
        list_request = next(entry for entry in requests if entry[2].get("method") == "tools/list")
        headers = list_request[1]
        assert headers["content-type"] == "application/json"
        assert "text/event-stream" in headers["accept"]


def test_http_non_2xx_includes_status_and_snippet() -> None:
    with _http_mcp_server() as (url, _server):
        async def scenario() -> None:
            client = HttpMCPClient(url + "/error", timeout_s=5.0)
            try:
                with pytest.raises(RuntimeError) as excinfo:
                    await client.list_tools()
            finally:
                await client.close()
            message = str(excinfo.value)
            assert "500" in message
            assert "upstream boom" in message

        _run(scenario())

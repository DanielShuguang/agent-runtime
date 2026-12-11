"""MCP 客户端适配：把外部 MCP server 的工具接进统一网关。

做法（第 2 条需求）：**不硬编码工具清单**——启动时向 server 拉 ``tools/list``，
逐个包装成 :class:`~agent_runtime.tools.gateway.ToolSpec` 注册进网关。
这样新增工具不需要改运行时代码，网关的白名单与幂等逻辑自动覆盖它们。

传输层只依赖标准库：

- :class:`StdioMCPClient`：子进程 + 行分隔 JSON-RPC 2.0（MCP 传输规范）；
- :class:`HttpMCPClient`：HTTP POST JSON-RPC，兼容 JSON 与 SSE（``text/event-stream``）响应。

两者都满足 :class:`MCPClient` 结构化契约，:class:`MCPToolAdapter` 不关心底层传输。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import urllib.error
import urllib.request
from collections import deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from ..config import Envelope
from .gateway import ToolSpec

# MCP 2024-11-05 是当前主流 server 的基线协议；升级协议需要同步改 stub 与测试。
PROTOCOL_VERSION = "2024-11-05"
CLIENT_INFO = {"name": "agent-runtime", "version": "0.1.0"}

# 工具名只允许这些字符（MCP 工具名可能含空格、斜杠、中文，进网关前统一清洗）。
_NAME_SAFE = re.compile(r"[^A-Za-z0-9_.-]")

# stdio 单行响应上限：大工具的 content 可能超过 asyncio 默认的 64 KiB。
_STREAM_LIMIT = 1024 * 1024

# 未被请求消费的响应最多缓存这么多条，避免畸形 server 撑爆内存。
_MAX_OUT_OF_ORDER = 32


class MCPClient(Protocol):
    """MCP 传输层契约（stdio / http 都实现它）。"""

    async def list_tools(self) -> list[dict[str, Any]]: ...

    async def call_tool(self, name: str, arguments: Mapping[str, Any]) -> Any: ...

    async def close(self) -> None: ...


# ---- JSON-RPC 响应解析（两种传输共用） ---------------------------------------


def _response_detail(error: Any) -> str:
    """把 JSON-RPC ``error`` 字段压成一句可读的中文错误。"""
    if isinstance(error, dict):
        code = error.get("code")
        message = error.get("message")
        data = error.get("data")
        detail = message if message not in (None, "") else data
        if detail in (None, ""):
            detail = error
        return f"[{code}] {detail}" if code is not None else str(detail)
    return str(error)


def _unwrap_response(message: Any, method: str) -> Any:
    """校验 JSON-RPC 响应并取出 ``result``；错误响应统一转 RuntimeError。"""
    if not isinstance(message, dict):
        raise TypeError(
            f"MCP {method} 响应格式非法：期望 JSON 对象，收到 {type(message).__name__}"
        )
    error = message.get("error")
    if error:
        raise RuntimeError(f"MCP {method} 返回错误：{_response_detail(error)}")
    return message.get("result")


def _tools_from_result(result: Any) -> list[dict[str, Any]]:
    """从 ``tools/list`` 的 result 中取出工具列表（容忍缺省，但拒绝错误类型）。"""
    if not isinstance(result, dict):
        raise TypeError("MCP tools/list 响应格式非法：result 不是对象")
    tools = result.get("tools")
    if tools is None:
        return []
    if not isinstance(tools, list):
        raise TypeError("MCP tools/list 响应格式非法：result.tools 不是列表")
    return [tool for tool in tools if isinstance(tool, dict)]


def _content_text(content: Any) -> str:
    """把 MCP content 数组里的文本拼起来，用于错误提示。"""
    if isinstance(content, list):
        parts = [
            item["text"]
            for item in content
            if isinstance(item, dict)
            and item.get("type") == "text"
            and isinstance(item.get("text"), str)
        ]
        if parts:
            return "\n".join(parts)
    if content is None:
        return "未知错误"
    return str(content)


def _tool_result_payload(tool_name: str, result: Any) -> Any:
    """``tools/call`` 结果处理：``isError`` 抛错，否则原样返回 ``content``。"""
    if not isinstance(result, dict):
        raise TypeError(f"MCP 工具 {tool_name} 的响应格式非法：result 不是对象")
    if result.get("isError"):
        raise RuntimeError(f"MCP 工具 {tool_name} 执行失败：{_content_text(result.get('content'))}")
    return result.get("content")


def _snippet(raw: bytes | str, limit: int = 300) -> str:
    """响应片段：去换行、截断，空响应给明确占位符。"""
    text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
    text = " ".join(text.split())
    return text[:limit] if text else "(空响应)"


def _parse_sse(body: str) -> Any:
    """解析 SSE 响应体：扫描 ``data:`` 行，返回最后一个可解析的 JSON。

    只支持单行 ``data: <json>``（MCP 的 Streamable HTTP 实际就是这么发的）；
    多行 data 拼接与 ``event:``/``id:`` 字段不参与解析。
    """
    last: Any = None
    found = False
    for line in body.splitlines():
        stripped = line.strip()
        if not stripped.startswith("data:"):
            continue
        payload = stripped[len("data:") :].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            candidate = json.loads(payload)
        except json.JSONDecodeError:
            continue
        last = candidate
        found = True
    if not found:
        raise RuntimeError(f"MCP SSE 响应中没有可解析的 data JSON：{_snippet(body)}")
    return last


# ---- stdio 传输 ---------------------------------------------------------------


class StdioMCPClient:
    """通过子进程 stdin/stdout 走行分隔 JSON-RPC 2.0 的 MCP 客户端。

    启动是惰性的：第一次调用 :meth:`list_tools` / :meth:`call_tool` 时才拉起进程并
    完成 ``initialize`` 握手。读取由独立任务负责，按请求 id 把响应分发给等待者；
    通知（无 id）与不匹配 id 的消息会被忽略/缓存。
    """

    def __init__(
        self,
        command: list[str],
        *,
        env: Mapping[str, str] | None = None,
        timeout_s: float = 10.0,
    ) -> None:
        if not command:
            raise ValueError("command 不能为空")
        self.command = list(command)
        self.env = dict(env) if env is not None else None
        self.timeout_s = float(timeout_s)
        self._proc: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._write_lock = asyncio.Lock()
        self._start_lock = asyncio.Lock()
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._out_of_order: dict[int, dict[str, Any]] = {}
        self._abandoned: set[int] = set()
        self._stderr_tail: deque[str] = deque(maxlen=100)
        self._next_id = 1
        self._started = False
        self._closed = False

    # -- 公共 API ----------------------------------------------------------

    async def list_tools(self) -> list[dict[str, Any]]:
        """握手后请求 ``tools/list``。"""
        await self._ensure_started()
        result = await self._request("tools/list", {})
        return _tools_from_result(result)

    async def call_tool(self, name: str, arguments: Mapping[str, Any]) -> Any:
        """请求 ``tools/call``，原样返回 ``result.content``。"""
        await self._ensure_started()
        result = await self._request("tools/call", {"name": name, "arguments": dict(arguments)})
        return _tool_result_payload(name, result)

    async def close(self) -> None:
        """终止子进程（先 terminate，超时再 kill），并取消读取任务。"""
        if self._closed:
            return
        self._closed = True
        self._fail_pending(RuntimeError("MCP 客户端已关闭"))
        await self._force_stop()

    # -- 启动与握手 --------------------------------------------------------

    async def _ensure_started(self) -> None:
        if self._closed:
            raise RuntimeError("MCP stdio 客户端已关闭")
        if self._started:
            return
        async with self._start_lock:
            if self._started:
                return
            if self._closed:
                raise RuntimeError("MCP stdio 客户端已关闭")
            merged_env = _subprocess_env(self.env)
            try:
                self._proc = await asyncio.create_subprocess_exec(
                    *self.command,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=merged_env,
                    limit=_STREAM_LIMIT,
                )
            except FileNotFoundError as exc:
                raise RuntimeError(f"MCP server 启动失败：找不到可执行文件 {self.command[0]!r}") from exc
            except OSError as exc:
                raise RuntimeError(f"MCP server 启动失败：{exc}") from exc
            self._reader_task = asyncio.create_task(
                self._read_loop(), name=f"mcp-stdio-reader-{self._proc.pid}"
            )
            self._stderr_task = asyncio.create_task(
                self._drain_stderr(), name=f"mcp-stdio-stderr-{self._proc.pid}"
            )
            try:
                await self._request(
                    "initialize",
                    {
                        "protocolVersion": PROTOCOL_VERSION,
                        "capabilities": {},
                        "clientInfo": dict(CLIENT_INFO),
                    },
                )
                # MCP 规范：initialize 响应之后必须再发 initialized 通知，server 才开始工作。
                await self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
                self._started = True
            except BaseException:
                await self._force_stop()
                raise

    # -- 请求 / 读取 -------------------------------------------------------

    async def _request(self, method: str, params: Mapping[str, Any]) -> Any:
        proc = self._proc
        if self._closed:
            raise RuntimeError("MCP stdio 客户端已关闭")
        if proc is None or proc.returncode is not None:
            raise self._process_gone_error()

        request_id = self._next_id
        self._next_id += 1
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        # 乱序响应可能先于请求注册到达；真正实现是“先注册再发送”，这里只是兜底。
        buffered = self._out_of_order.pop(request_id, None)
        if buffered is not None and not future.done():
            future.set_result(buffered)
        try:
            await self._send(
                {"jsonrpc": "2.0", "id": request_id, "method": method, "params": dict(params)}
            )
            message = await asyncio.wait_for(future, timeout=self.timeout_s)
        except TimeoutError as exc:
            # 迟到的响应不应再进缓存；记下 id 让读取循环丢弃。
            self._abandoned.add(request_id)
            raise RuntimeError(
                f"MCP 超时: {method} 在 {self.timeout_s:g}s 内未响应（server={self.command[0]!r}）"
            ) from exc
        finally:
            self._pending.pop(request_id, None)
        return _unwrap_response(message, method)

    async def _send(self, message: Mapping[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None:
            raise RuntimeError("MCP server 未启动")
        data = json.dumps(message, ensure_ascii=False).encode("utf-8") + b"\n"
        try:
            async with self._write_lock:
                proc.stdin.write(data)
                await proc.stdin.drain()
        except OSError as exc:
            raise self._process_gone_error() from exc

    async def _read_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        try:
            while True:
                try:
                    raw = await proc.stdout.readline()
                except ValueError as exc:  # 单行超过 limit
                    self._fail_pending(RuntimeError(f"MCP 响应行读取失败：{exc}"))
                    return
                if not raw:
                    break
                line = raw.strip()
                if not line:
                    continue
                try:
                    message = json.loads(line.decode("utf-8", "replace"))
                except json.JSONDecodeError:
                    continue  # server 的日志混进 stdout 时不让它打断协议
                if not isinstance(message, dict):
                    continue
                if "id" not in message or "method" in message:
                    continue  # 通知或 server→client 请求：本适配层暂不处理
                message_id = message.get("id")
                if not isinstance(message_id, int):
                    continue
                if message_id in self._abandoned:
                    self._abandoned.discard(message_id)
                    continue
                future = self._pending.pop(message_id, None)
                if future is None:
                    if len(self._out_of_order) >= _MAX_OUT_OF_ORDER:
                        self._out_of_order.pop(next(iter(self._out_of_order)))
                    self._out_of_order[message_id] = message
                    continue
                if not future.done():
                    future.set_result(message)
        finally:
            self._fail_pending(self._process_gone_error())

    async def _drain_stderr(self) -> None:
        """持续抽干 stderr（否则管道写满会卡住 server），并留尾部用于报错。"""
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        while True:
            raw = await proc.stderr.readline()
            if not raw:
                break
            text = raw.decode("utf-8", "replace").strip()
            if text:
                self._stderr_tail.append(text)

    # -- 收尾辅助 ----------------------------------------------------------

    def _process_gone_error(self) -> RuntimeError:
        tail = "".join(self._stderr_tail).strip()
        if tail:
            return RuntimeError(f"MCP server 已退出（stderr：{tail[-500:]}）")
        return RuntimeError("MCP server 已退出")

    def _fail_pending(self, exc: BaseException) -> None:
        pending = list(self._pending.values())
        self._pending.clear()
        for future in pending:
            if not future.done():
                # 每个 future 一个独立异常，避免共享 traceback 串线。
                future.set_exception(RuntimeError(str(exc)))

    async def _force_stop(self) -> None:
        proc = self._proc
        if proc is not None and proc.returncode is None:
            try:
                if proc.stdin is not None and not proc.stdin.is_closing():
                    proc.stdin.close()
            except OSError:
                pass
            try:
                proc.terminate()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=3.0)
            except TimeoutError:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(proc.wait(), timeout=3.0)
                except TimeoutError:
                    pass
        tasks = [task for task in (self._reader_task, self._stderr_task) if task is not None]
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._reader_task = None
        self._stderr_task = None
        if proc is not None:
            # Process 没有公开的 close()；显式关闭子进程传输，避免管道资源留到 GC。
            transport = getattr(proc, "_transport", None)
            if transport is not None:
                transport.close()


# ---- HTTP 传输 ----------------------------------------------------------------


class HttpMCPClient:
    """通过 HTTP POST 走 JSON-RPC 2.0 的 MCP 客户端。

    兼容两种响应：普通 ``application/json``，以及 MCP Streamable HTTP 的
    ``text/event-stream``（取最后一个 ``data:`` JSON）。initialize 握手惰性执行一次。
    """

    def __init__(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        timeout_s: float = 10.0,
    ) -> None:
        if not url:
            raise ValueError("url 不能为空")
        self.url = url
        self.headers = dict(headers) if headers is not None else {}
        self.timeout_s = float(timeout_s)
        self._next_id = 1
        self._initialized = False
        self._init_lock = asyncio.Lock()

    async def list_tools(self) -> list[dict[str, Any]]:
        await self._ensure_initialized()
        result = await self._request("tools/list", {})
        return _tools_from_result(result)

    async def call_tool(self, name: str, arguments: Mapping[str, Any]) -> Any:
        await self._ensure_initialized()
        result = await self._request("tools/call", {"name": name, "arguments": dict(arguments)})
        return _tool_result_payload(name, result)

    async def close(self) -> None:
        """HTTP 是无状态传输：没有本地资源需要释放。"""

    async def _ensure_initialized(self) -> None:
        if self._initialized:
            return
        async with self._init_lock:
            if self._initialized:
                return
            await self._request(
                "initialize",
                {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": dict(CLIENT_INFO),
                },
            )
            await self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})
            self._initialized = True

    async def _request(self, method: str, params: Mapping[str, Any]) -> Any:
        request_id = self._next_id
        self._next_id += 1
        status, content_type, raw = await self._post(
            {"jsonrpc": "2.0", "id": request_id, "method": method, "params": dict(params)}
        )
        body = raw.decode("utf-8", "replace")
        if "text/event-stream" in content_type.lower():
            message = _parse_sse(body)
        else:
            try:
                message = json.loads(body)
            except json.JSONDecodeError as exc:
                raise RuntimeError(
                    f"MCP 响应不是合法 JSON（HTTP {status}）：{_snippet(raw)}"
                ) from exc
        return _unwrap_response(message, method)

    async def _post(self, payload: Mapping[str, Any]) -> tuple[int, str, bytes]:
        """POST 一条 JSON-RPC 消息，返回 ``(status, content_type, body)``。"""
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        headers.update(self.headers)

        def _do() -> tuple[int, str, bytes]:
            request = urllib.request.Request(self.url, data=body, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(request, timeout=self.timeout_s) as response:
                    status = int(response.status)
                    snippet = response.headers.get("Content-Type", "")
                    data = response.read()
            except urllib.error.HTTPError as exc:
                raise RuntimeError(f"MCP HTTP {exc.code}: {_snippet(exc.read())}") from exc
            except urllib.error.URLError as exc:
                # urllib 把连接/读超时也包进 URLError，这里翻译回统一的超时文案。
                if isinstance(exc.reason, TimeoutError):
                    detail = f"MCP 超时: {self.url} 在 {self.timeout_s:g}s 内未响应"
                else:
                    detail = f"MCP HTTP 请求失败: {exc.reason}"
                raise RuntimeError(detail) from exc
            except TimeoutError as exc:
                raise RuntimeError(f"MCP 超时: {self.url} 在 {self.timeout_s:g}s 内未响应") from exc
            if not 200 <= status < 300:
                raise RuntimeError(f"MCP HTTP {status}: {_snippet(data)}")
            return status, snippet, data

        try:
            return await asyncio.wait_for(asyncio.to_thread(_do), timeout=self.timeout_s + 1.0)
        except TimeoutError as exc:
            raise RuntimeError(f"MCP 超时: {self.url} 在 {self.timeout_s:g}s 内未响应") from exc


# ---- 工具包装与多 server 发现 -------------------------------------------------


def _sanitize_tool_name(server_name: str, tool_name: str) -> str:
    """``mcp__<server>__<tool>``，只保留 ``[A-Za-z0-9_.-]``，其余替换成 ``_``。"""
    return _NAME_SAFE.sub("_", f"mcp__{server_name}__{tool_name}")


def _required_fields(schema: Any) -> tuple[str, ...]:
    """从 ``inputSchema`` 映射 required，并宽容地过滤掉未在 properties 里声明的名字。"""
    if not isinstance(schema, dict):
        return ()
    raw_required = schema.get("required")
    if not isinstance(raw_required, list):
        return ()
    properties = schema.get("properties")
    allowed = properties if isinstance(properties, dict) else {}
    result: list[str] = []
    for item in raw_required:
        if isinstance(item, str) and item in allowed and item not in result:
            result.append(item)
    return tuple(result)


def _make_tool_fn(client: MCPClient, tool_name: str) -> Callable[..., Awaitable[Any]]:
    """生成绑定 **当前** ``client`` 与 ``tool_name`` 的异步闭包。

    通过工厂参数绑定而不是循环变量，避免所有工具最后都指向同一个名字。
    """

    async def _fn(**args: Any) -> Any:
        return await client.call_tool(tool_name, args)

    return _fn


#: 子进程必需的系统变量白名单。**不要**默认继承整个 ``os.environ``——否则
#: ``ARV_SMTP_PASSWORD``、模型 API Key 等都会被第三方 MCP server 读到。
_ENV_WHITELIST = (
    "PATH",
    "PATHEXT",
    "SYSTEMROOT",
    "COMSPEC",
    "WINDIR",
    "HOME",
    "USERPROFILE",
    "TEMP",
    "TMP",
    "LANG",
    "LC_ALL",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
)


def _subprocess_env(extra: Mapping[str, str] | None) -> dict[str, str]:
    """构造 MCP 子进程环境：系统必需变量 + 调用方显式传入的变量。"""
    env = {key: os.environ[key] for key in _ENV_WHITELIST if key in os.environ}
    if extra:
        env.update({str(k): str(v) for k, v in extra.items()})
    return env


@dataclass(slots=True)
class MCPToolAdapter:
    """把 MCP 工具包装成网关可注册的形式。

    设计要点：
      1. ``spec.name`` 加前缀 ``mcp__<server>__<tool>``，避免与内置工具命名冲突；
      2. ``required`` 从 MCP 的 ``inputSchema.required`` 映射，不要手抄；
      3. ``side_effect`` 无法从 schema 推断——**默认按 True 处理**（保守）；
      4. 是否强制审批由部署方的 ``requires_approval`` 显式决定，默认 False；
         调用方若知道某台 server 有写操作，应显式打开（网关/执行层负责生效）；
      5. 超时与重试由 steps 层控制，适配器不自己做重试（否则会破坏幂等判定的时序）。
    """

    server_name: str
    client: MCPClient
    requires_approval: bool = False

    async def discover(self) -> list[ToolSpec]:
        """拉取 ``tools/list`` 并逐个生成 :class:`ToolSpec`。"""
        tools = await self.client.list_tools()
        specs: list[ToolSpec] = []
        seen: dict[str, str] = {}
        for tool in tools:
            if not isinstance(tool, dict):
                continue
            raw_name = tool.get("name")
            if not isinstance(raw_name, str) or not raw_name.strip():
                # 声明不完整的工具直接跳过：不因为一个坏条目废掉整台 server。
                continue
            tool_name = raw_name.strip()
            spec_name = _sanitize_tool_name(self.server_name, tool_name)
            if spec_name in seen:
                raise ValueError(
                    f"MCP server {self.server_name} 的工具 {seen[spec_name]!r} 与 "
                    f"{tool_name!r} 清洗后重名：{spec_name}"
                )
            seen[spec_name] = tool_name

            description = tool.get("description")
            fn = _make_tool_fn(self.client, tool_name)
            if isinstance(description, str) and description.strip():
                fn.__doc__ = description.strip()
            else:
                fn.__doc__ = f"调用 MCP 工具 {tool_name}（server={self.server_name}）"
            specs.append(
                ToolSpec(
                    name=spec_name,
                    required=_required_fields(tool.get("inputSchema")),
                    side_effect=True,
                    fn=fn,
                    description=(
                        description.strip()
                        if isinstance(description, str) and description.strip()
                        else f"调用 MCP 工具 {tool_name}（server={self.server_name}）"
                    ),
                    requires_approval=self.requires_approval,
                )
            )
        return specs


async def discover_servers(
    adapters: Sequence[MCPToolAdapter],
) -> tuple[list[ToolSpec], list[str]]:
    """并行发现多台 MCP server 的工具。

    返回 ``(specs, errors)``：单台 server 失败只记中文错误、不影响其他 server；
    跨 server 同名工具保留第一个，并在 errors 里记录冲突。
    """
    if not adapters:
        return [], []
    Envelope().check_mcp_servers(len(adapters))
    results = await asyncio.gather(
        *(adapter.discover() for adapter in adapters), return_exceptions=True
    )
    specs: list[ToolSpec] = []
    errors: list[str] = []
    owners: dict[str, str] = {}
    for adapter, result in zip(adapters, results, strict=True):
        if isinstance(result, BaseException):
            errors.append(f"MCP server {adapter.server_name} 工具发现失败：{result}")
            continue
        for spec in result:
            first_owner = owners.get(spec.name)
            if first_owner is not None:
                errors.append(
                    f"MCP 工具名冲突：{spec.name} 已由 server {first_owner} 提供，"
                    f"忽略 server {adapter.server_name} 的同名工具"
                )
                continue
            owners[spec.name] = adapter.server_name
            specs.append(spec)
    return specs, errors

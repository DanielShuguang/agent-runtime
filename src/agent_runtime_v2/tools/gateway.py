"""统一调用网关：白名单 + 身份 + 幂等键。

三件事都必须在这里做完，缺一个就有一条需求不成立：

| 机制 | 不做的后果 |
|---|---|
| 白名单（按角色） | 第 5 条需求（权限隔离）不成立 |
| 身份（user_id/org_id） | 回调、审计、记忆都分不清是谁 |
| 确定性幂等键 | 第 4 条需求（恢复不重复）在**外部世界**不成立 |

网关是**唯一副作用出口**：审计由 ``runtime/steps.py`` 写，重试由上层控制，
网关自己只负责"按身份放行、按幂等键去重、按超时兜底"。
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from ..audit.side_effects import SideEffectStore
from ..domain.events import canonical


def call_key(run_id: str, step_id: str, tool: str, args: Mapping[str, Any]) -> str:
    """确定性幂等键：``"call_" + sha256(canonical({...}))[:24]``。

    必须是**纯函数**（ADR-003）：重放时算出来要完全一样，所以不能含时间戳、UUID、进程 id。
    参数语义变化会得到不同的键——这是期望行为（同样的逻辑调用才是同一个键）。
    """
    body = canonical({"run_id": run_id, "step_id": step_id, "tool": tool, "args": dict(args)})
    return "call_" + hashlib.sha256(body.encode("utf-8")).hexdigest()[:24]


class ToolError(RuntimeError):
    """工具调用失败。**必须携带幂等键**，否则对账时无法判断"到底发出去没有"。"""

    def __init__(self, tool: str, idempotency_key: str, cause: BaseException | str) -> None:
        super().__init__(f"工具 {tool} 调用失败（幂等键 {idempotency_key}）：{cause}")
        self.tool = tool
        self.idempotency_key = idempotency_key
        self.cause = cause


@dataclass(slots=True)
class ToolSpec:
    """工具声明。``fn`` 是纯执行函数，不含重试与审计（那些在网关与 steps 层）。

    ``requires_approval`` 是给 planner 的**建议**：MCP 工具无法从 schema 判断有没有
    副作用，默认置 True（宁可多审批，不可静默副作用）。真正的审批判定看计划里的
    ``requires_approval``，plan 才是可审计、可回放的。
    """

    name: str
    required: tuple[str, ...] = ()
    side_effect: bool = False
    fn: Callable[..., Awaitable[Any]] | None = None
    description: str = ""
    requires_approval: bool = False

    def check_args(self, args: Mapping[str, Any]) -> None:
        missing = [k for k in self.required if k not in args]
        if missing:
            raise ValueError(f"{self.name} 缺少必需参数 {missing}（收到 {sorted(args)}）")


def _json_roundtrip(value: Any) -> Any:
    """把结果规范化为可 JSON 序列化的形式（tuple→list、datetime→str）。

    幂等表里存的就是它，重放时读出来的必须与首次返回完全一致，否则"复用结果"会漂移。
    """
    return json.loads(json.dumps(value, ensure_ascii=False, sort_keys=True, default=str))


def _mark_deduped(result: Any, *, deduped: bool) -> Any:
    if isinstance(result, Mapping):
        return {**dict(result), "deduped": deduped}
    return {"value": result, "deduped": deduped}


@dataclass(slots=True)
class Gateway:
    """工具网关。

    ``allowed`` 是**当前身份**被允许调用的工具集合（由 M5 的权限模型算出，不由调用方传入）。
    """

    tools: dict[str, ToolSpec] = field(default_factory=dict)
    allowed: frozenset[str] = frozenset()
    user_id: str = ""
    org_id: str = ""
    side_effects: SideEffectStore | None = None
    timeout_s: float = 300.0

    def register(self, spec: ToolSpec) -> None:
        if spec.name in self.tools:
            raise ValueError(f"工具重复注册：{spec.name}")
        self.tools[spec.name] = spec

    def ensure_allowed(self, name: str) -> None:
        if name not in self.tools:
            raise PermissionError(f"未知工具：{name}")
        if name not in self.allowed:
            raise PermissionError(
                f"{self.user_id or '<anonymous>'} 无权调用 {name}（org={self.org_id}）"
            )

    async def invoke(
        self,
        name: str,
        args: Mapping[str, Any],
        *,
        idempotency_key: str,
    ) -> Any:
        """调用工具。**唯一副作用出口。**

        顺序是刻意的：先查幂等表，再调用，最后写表。这样"发出去但没来得及记账"的
        崩溃窗口里重放会走"查表命中"分支——但窗口本身仍存在，所以外部 API 还需要
        接受同一个幂等键（邮件用确定性 external_id 兜底）。
        """
        self.ensure_allowed(name)
        spec = self.tools[name]
        spec.check_args(args)
        if spec.fn is None:
            raise ToolError(name, idempotency_key, "工具没有绑定执行函数")

        if spec.side_effect and self.side_effects is not None:
            hit = self.side_effects.get(idempotency_key)
            if hit is not None:
                # 重放命中：**不碰外部世界**，直接复用上次结果。
                return _mark_deduped(hit.result, deduped=True)

        call_kwargs = dict(args)
        # 外部工具需要把同一个幂等键发给下游服务，但内置工具不一定声明这个参数；
        # 只有函数签名里真的有 ``idempotency_key`` 时才传，保持 ToolSpec 向后兼容。
        try:
            if "idempotency_key" in inspect.signature(spec.fn).parameters:
                call_kwargs["idempotency_key"] = idempotency_key
        except (TypeError, ValueError):  # pragma: no cover - 内建函数签名总是可反射
            pass
        try:
            coro = spec.fn(**call_kwargs)
            result = await asyncio.wait_for(coro, timeout=self.timeout_s)
        except TimeoutError as exc:
            raise ToolError(name, idempotency_key, f"超过 {self.timeout_s:g} 秒未返回") from exc
        except ToolError:
            raise
        except Exception as exc:
            raise ToolError(name, idempotency_key, f"{type(exc).__name__}: {exc}") from exc

        normalized = _json_roundtrip(result)
        if spec.side_effect:
            external_id = None
            if isinstance(normalized, Mapping):
                raw_id = normalized.get("external_id")
                external_id = str(raw_id) if raw_id is not None else None
            if self.side_effects is not None:
                self.side_effects.put(
                    idempotency_key,
                    channel=name,
                    result=normalized,
                    external_id=external_id,
                )
            normalized = _mark_deduped(normalized, deduped=False)
        return normalized

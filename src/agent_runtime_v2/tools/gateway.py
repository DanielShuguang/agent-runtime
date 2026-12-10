"""统一调用网关：白名单 + 身份 + 幂等键。

三件事都必须在这里做完，缺一个就有一条需求不成立：

| 机制 | 不做的后果 |
|---|---|
| 白名单（按角色） | 第 5 条需求（权限隔离）不成立 |
| 身份（user_id/org_id） | 回调、审计、记忆都分不清是谁 |
| 确定性幂等键 | 第 4 条需求（恢复不重复）在**外部世界**不成立 |
"""

from __future__ import annotations

import hashlib
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from ..domain.events import canonical


def call_key(run_id: str, step_id: str, tool: str, args: Mapping[str, Any]) -> str:
    """确定性幂等键：``"call_" + sha256(canonical({...}))[:24]``。

    必须是**纯函数**（ADR-003）：重放时算出来要完全一样，所以不能含时间戳、UUID、进程 id。
    参数语义变化会得到不同的键——这是期望行为（同样的逻辑调用才是同一个键）。
    """
    body = canonical({"run_id": run_id, "step_id": step_id, "tool": tool, "args": dict(args)})
    return "call_" + hashlib.sha256(body.encode("utf-8")).hexdigest()[:24]


@dataclass(slots=True)
class ToolSpec:
    """工具声明。``fn`` 是纯执行函数，不含重试与审计（那些在网关与 steps 层）。"""

    name: str
    required: tuple[str, ...] = ()
    side_effect: bool = False
    fn: Callable[..., Awaitable[Any]] | None = None

    def check_args(self, args: Mapping[str, Any]) -> None:
        missing = [k for k in self.required if k not in args]
        if missing:
            raise ValueError(f"{self.name} 缺少必需参数 {missing}（收到 {sorted(args)}）")


@dataclass(slots=True)
class Gateway:
    """工具网关。

    ``allowed`` 是**当前身份**被允许调用的工具集合（由 M5 的权限模型算出，不由调用方传入）。
    """

    tools: dict[str, ToolSpec] = field(default_factory=dict)
    allowed: frozenset[str] = frozenset()
    user_id: str = ""
    org_id: str = ""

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

        TODO(M2): 实现骨架
          1. ``ensure_allowed(name)``；``spec.check_args(args)``
          2. 若 ``spec.side_effect``：先查 ``side_effects`` 表（幂等键命中则直接返回上次结果）
          3. 调用 ``spec.fn(**args)``，完成后写入 ``side_effects``（外部 id 一并存）
          4. 任何失败都要带上 ``idempotency_key`` 抛给上层，便于对账
        """
        raise NotImplementedError("M2：网关调用待实现")

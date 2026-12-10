"""单步执行：把一次工具调用包成 durable 边界。

一个"步"由三段 durable 调用组成（这是本项目最关键的三行代码）::

    ctx.run("intent:" + sid, ...)   # ① 记意图
    ctx.run("call:"   + sid, ...)   # ② 产生副作用（恰好一次）
    ctx.run("result:" + sid, ...)   # ③ 记结果

只要 ①③ 也是 durable 的，崩溃点在哪儿都不会出现"执行了但没记住"或"记住了但没执行"。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..domain.state import StepState


@dataclass(slots=True)
class StepOutcome:
    step_id: str
    ok: bool
    result: dict[str, Any]
    replayed: bool = False


async def execute_step(ctx: Any, step: StepState) -> StepOutcome:
    """执行一个步骤。

    TODO(S2): 最小实现——``ScriptedPlanner`` 计划里的 ``web_search`` 步，
        验证 ``kill -9`` 后不重新调用。
    TODO(S3): 补齐 intent/result 两段审计与 ``orphan_intents`` 对账分支。
    TODO(M2): 接 ``tools/gateway.py``，让工具调用只经网关（含白名单与身份）。
    """
    raise NotImplementedError("S2：单步 durable 执行待实现")

"""一个 run 的控制流（Restate workflow）。

**骨架说明**：本文件当前只有契约与注释，不含实现。落地顺序见 ``HANDOFF.md`` 的 S2 → S3 → S4。

控制流长这样（三个 durable 边界，见 docs/03 的"双写陷阱"）::

    intent  = ctx.run("intent:"+sid,  record_intent)      # 写审计：我要发出去了
    result  = ctx.run("call:"+sid,    gateway.invoke)     # 真正产生副作用（恰好一次）
    ledger  = ctx.run("result:"+sid,  record_result)      # 写审计：发出去的结果

⚠️ 三个 ``ctx.run`` 的闭包**不得捕获可变状态**（重放时用的是当时的闭包，捕获内存变量会漂移）。
参数一律从 ``ctx`` 或不可变快照里取。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

#: 在 Restate 里注册的 workflow 名。
WORKFLOW_NAME = "AgentRun"


class RunRequest(dict):
    """提交任务的入参（dict 子类，方便直接作为 Restate 的 payload）。"""


async def run_agent(ctx: Any, req: Mapping[str, Any]) -> dict[str, Any]:
    """执行一个任务。返回 ``{"status": ..., "steps": ..., "tool_calls": ...}``。

    TODO(M3): 接入 Restate 后按下列骨架实现（局部函数即 durable 边界）::

        run_id = ctx.key
        ledger.append(run_id, EventType.RUN_CREATED, {...})
        ledger.append(run_id, EventType.RUN_CLAIMED, {"fence": 1, "owner": ctx.instance_id})

        plan = await ctx.run("plan", lambda: planner.plan(req["task"]))
        ledger.append(run_id, EventType.PLAN_READY, {"plan": plan.as_dict()})

        for step in plan:
            if step.requires_approval:
                ok = await gates.await_approval(ctx, step.step_id)
                if not ok:
                    ledger.append(run_id, EventType.RUN_CANCELLED, {"reason": "approval_rejected"})
                    return {"status": "cancelled"}
            await steps.execute_step(ctx, step)

        ledger.append(run_id, EventType.RUN_COMPLETED, {"steps_total": len(plan)})
        return {"status": "completed", "steps": len(plan)}

    TODO(S3): 崩溃恢复时**先查** ``state.orphan_intents``，命中则走对账分支而不是重放。
    """
    raise NotImplementedError("M3/S2：控制流待接入 Restate，见 HANDOFF.md 的开工顺序")

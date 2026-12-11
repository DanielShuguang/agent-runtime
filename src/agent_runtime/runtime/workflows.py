"""编排：一个 run 的完整生命周期（Restate Workflow 的本地等价物）。

生命周期（docs/01 §3）::

    run.created → run.claimed → plan.ready → [per step: intent → call → result → completed]
    → run.completed | run.failed | run.cancelled
    有审批的步骤在 call 之前插入 approval.requested → (挂起) → approval.resolved

**取消语义**：审批被拒即取消整个 run（不是只跳过这一步）。理由：需要审批的步骤通常是
"对外发信"这类不可撤回动作，拒绝意味着人判断这条路线不该走，继续执行后续步骤没有意义。

**恢复语义**：函数从头执行，所有"写"都经过 durable 段或 ``record_once``，因此恢复是安全的；
``Suspended`` 会一路抛到 ``LocalRuntime``，让 run 停在 waiting_approval。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from ..audit.ledger import Ledger
from ..config import Envelope
from ..domain.events import EventType, InvariantError
from ..domain.state import STEP_DONE, STEP_FAILED, RunState
from ..tools.gateway import Gateway
from .budget import budget_payload
from .gates import await_approval
from .planner import Plan, validate_plan
from .recording import record_once
from .steps import StepError, execute_step

WORKFLOW_NAME = "AgentRun"


@dataclass(slots=True)
class RuntimeDeps:
    """运行期依赖。显式注入（而不是全局单例），测试里就能换成故障网关。"""

    ledger: Ledger
    gateway: Gateway
    planner: Any
    approval_timeout_s: float = 24 * 60 * 60
    registry: Any = None
    config: Any = None
    #: 长期记忆渲染出的提示块；只作规划参考，不进入审计事件（可能含隐私）。
    memory_prompt: str = ""
    #: 命中的技能包提示块；与长期记忆一起作为"参考资料"交给规划器。
    skills_prompt: str = ""
    #: 长期记忆与技能库（Restate 适配层按请求渲染提示块）。
    memory: Any = None
    skills: Any = None


@dataclass(slots=True)
class RunRequest:
    """提交给 workflow 的入参。``run_id`` 由调用方生成，保证提交幂等。"""

    run_id: str
    task: str
    user_id: str
    org_id: str
    #: Restate 入口用；本地入口在 LocalRuntime 里已完成鉴权，不需要再传。
    token: str = ""

    def as_dict(self) -> dict[str, str]:
        return {
            "run_id": self.run_id,
            "task": self.task,
            "user_id": self.user_id,
            "org_id": self.org_id,
        }


def _budget_stop(deps: RuntimeDeps, run_id: str) -> dict[str, Any] | None:
    """超过信封时长就写审计并终止；返回终止摘要，未超限返回 None。"""
    envelope = getattr(getattr(deps, "config", None), "envelope", None) or Envelope()
    payload = budget_payload(deps.ledger, run_id, envelope.max_run_seconds)
    if payload is None:
        return None
    record_once(
        deps.ledger,
        run_id,
        EventType.BUDGET_EXCEEDED,
        payload,
        match={"reason": payload["reason"]},
        actor="runtime",
    )
    record_once(
        deps.ledger,
        run_id,
        EventType.RUN_FAILED,
        {"error": str(payload["message"]), "reason": "budget_exceeded"},
        match={"reason": "budget_exceeded"},
        actor="runtime",
    )
    return summarize(deps.ledger.state(run_id))


def _planner_usage(deps: RuntimeDeps) -> dict[str, int]:
    """取规划器最近一次 token 用量；没有就返回空 dict（事件里不塞 null）。"""
    usage = getattr(deps.planner, "last_usage", None)
    return dict(usage) if isinstance(usage, dict) else {}


def summarize(state: RunState) -> dict[str, Any]:
    """给 CLI/评测的稳定摘要（字段名被 eval/runner 依赖，改动要同步）。"""
    return {
        "run_id": state.run_id,
        "status": state.status,
        "task": state.task,
        "steps": {sid: step.status for sid, step in state.steps.items()},
        "tool_calls": len(state.results),
        "event_count": state.event_count,
    }


def _plan_as_dict(plan: Any) -> dict[str, Any]:
    if isinstance(plan, Plan):
        return plan.as_dict()
    if isinstance(plan, Mapping):
        return dict(plan)
    raise TypeError(f"planner 返回了不支持的 Plan 类型：{type(plan).__name__}")


async def _plan(ctx: Any, task: str, deps: RuntimeDeps) -> dict[str, Any]:
    """durable 地生成计划。``planner.plan`` 允许同步（脚本）或异步（LLM）。"""

    async def generate() -> dict[str, Any]:
        # LLM 规划器支持带参考资料的入口；脚本规划器没有这个方法，忽略记忆与技能即可。
        context = "\n\n".join(
            part for part in (deps.memory_prompt, deps.skills_prompt) if part
        )
        if context and hasattr(deps.planner, "plan_with_context"):
            produced = deps.planner.plan_with_context(task, context)
        else:
            produced = deps.planner.plan(task)
        if hasattr(produced, "__await__"):
            produced = await produced
        return _plan_as_dict(produced)

    plan = await ctx.run("plan", generate)
    if not isinstance(plan, Mapping):
        raise TypeError(f"durable 计划应为 dict，实际 {type(plan).__name__}")
    steps = plan.get("steps")
    if not isinstance(steps, list):
        raise TypeError("计划缺少 steps 列表")
    validate_plan(
        [PlanStepProxy(step) for step in steps],
        max_steps=(deps.config.envelope.max_steps_per_run if deps.config else 100),
    )
    return dict(plan)


def _denied_steps(
    steps: list[dict[str, Any]], deps: RuntimeDeps, request: RunRequest
) -> list[tuple[str, str]]:
    """找出当前用户无权调用的步骤（工具名不在其白名单里）。

    权限必须在审批之前判定：等审批通过再因"无权调用"失败，会让审批人误以为
    自己的批准能生效；这里提前失败并给出明确原因。
    """
    if deps.registry is None:
        return []
    user = deps.registry.get(request.user_id)
    if user is None:
        return []
    allowed = deps.registry.allowed_tools(user)
    denied: list[tuple[str, str]] = []
    for raw in steps:
        tool = raw.get("tool")
        if raw.get("kind") == "tool" and tool and tool not in allowed:
            denied.append((str(raw.get("step_id", "")), str(tool)))
    return denied


class PlanStepProxy:
    """把已经序列化的计划步骤还原成 validate_plan 需要的属性视图。"""
    __slots__ = ("args", "kind", "requires_approval", "step_id", "tool")

    def __init__(self, raw: Any) -> None:
        if not isinstance(raw, Mapping):
            raise TypeError("计划步骤必须是对象")
        self.step_id = str(raw.get("step_id", ""))
        self.kind = str(raw.get("kind", "tool"))
        self.tool = raw.get("tool")
        self.args = raw.get("args") or {}
        self.requires_approval = bool(raw.get("requires_approval", False))


async def run_agent(ctx: Any, req: Mapping[str, Any] | RunRequest, deps: RuntimeDeps) -> dict[str, Any]:
    """执行整个 run（可被重复调用：恢复时从头跑，靠 durable 段跳过已完成工作）。"""
    request = req if isinstance(req, RunRequest) else RunRequest(**req)
    run_id = request.run_id
    state = deps.ledger.state(run_id)
    if state.is_terminal:
        return summarize(state)

    if state.event_count == 0:
        record_once(
            deps.ledger,
            run_id,
            EventType.RUN_CREATED,
            {"task": request.task, "user_id": request.user_id, "org_id": request.org_id},
            match={"run_id": run_id},
            actor=request.user_id,
        )
        state = deps.ledger.state(run_id)

    if state.fence == 0:
        try:
            record_once(
                deps.ledger,
                run_id,
                EventType.RUN_CLAIMED,
                {"fence": 1, "worker": "local"},
                match={"worker": "local"},
            )
        except InvariantError:
            # 另一个执行体已经先认领（跨进程竞争）：不要重复跑，直接返回当前状态。
            # 账本写入期校验会拒绝第二条 fence=1，这里把它当作"已有 worker"。
            return summarize(deps.ledger.state(run_id))
        state = deps.ledger.state(run_id)

    # 投影里的 plan 是步骤列表（fold 只保留规划动作，不保留 model 元数据）。
    if state.plan:
        plan: dict[str, Any] = {"steps": list(state.plan)}
    else:
        plan = await _plan(ctx, request.task, deps)
        record_once(
            deps.ledger,
            run_id,
            EventType.PLAN_READY,
            {
                "plan": plan.get("steps", []),
                "model": plan.get("model", "unknown"),
                "harness": plan.get("harness", "agent-runtime"),
                "usage": plan.get("usage") or _planner_usage(deps),
            },
            match={"model": plan.get("model", "unknown")},
        )
        state = deps.ledger.state(run_id)

    steps: list[dict[str, Any]] = list(plan.get("steps", []))
    denied = _denied_steps(steps, deps, request)
    if denied:
        step_id, tool = denied[0]
        message = f"用户 {request.user_id} 的角色无权调用工具 {tool}（步骤 {step_id}），任务未执行"
        record_once(
            deps.ledger,
            run_id,
            EventType.STEP_FAILED,
            {"step_id": step_id, "error": message, "error_type": "PermissionError"},
            match={"step_id": step_id},
        )
        record_once(
            deps.ledger,
            run_id,
            EventType.RUN_FAILED,
            {"error": message, "step_id": step_id},
            match={"step_id": step_id},
        )
        return summarize(deps.ledger.state(run_id))

    for raw in steps:
        step_id = str(raw.get("step_id", ""))
        stopped = _budget_stop(deps, run_id)
        if stopped is not None:
            return stopped
        step_state = state.steps.get(step_id)
        if step_state is not None and step_state.status == STEP_DONE:
            continue
        if step_state is not None and step_state.status == STEP_FAILED:
            return summarize(state)

        proxy = PlanStepProxy(raw)
        if proxy.requires_approval:
            approved = await await_approval(
                ctx,
                run_id=run_id,
                ledger=deps.ledger,
                step_id=step_id,
                action=f"调用工具 {proxy.tool} 执行步骤 {step_id}",
                risk=str(raw.get("risk", "medium")),
                timeout_s=deps.approval_timeout_s,
            )
            if not approved:
                record_once(
                    deps.ledger,
                    run_id,
                    EventType.RUN_CANCELLED,
                    {"reason": "approval_rejected", "step_id": step_id},
                    match={"step_id": step_id},
                )
                return summarize(deps.ledger.state(run_id))

        # 已完成步骤的结果从投影取（step.completed 里带了 result），供 $from 引用。
        step_results = {
            sid: entry.result
            for sid, entry in state.steps.items()
            # 空 dict / [] / "" 也是合法结果：不能按真假值过滤，否则
            # 下游 $from 会被误判成“引用了尚未完成的步骤”。
            if entry.status == STEP_DONE
        }
        try:
            await execute_step(
                ctx,
                proxy,  # type: ignore[arg-type] - 属性视图，duck typing
                run_id=run_id,
                ledger=deps.ledger,
                gateway=deps.gateway,
                results=step_results,
            )
        except StepError as exc:
            record_once(
                deps.ledger,
                run_id,
                EventType.RUN_FAILED,
                {"error": str(exc)[:2000], "step_id": exc.step_id},
                match={"step_id": exc.step_id},
            )
            return summarize(deps.ledger.state(run_id))
        # 立即刷新投影，下一步的参数解析能引用刚完成的结果。
        state = deps.ledger.state(run_id)
        stopped = _budget_stop(deps, run_id)
        if stopped is not None:
            return stopped

    record_once(
        deps.ledger,
        run_id,
        EventType.RUN_COMPLETED,
        {"steps_total": len(steps)},
        match={"steps_total": len(steps)},
    )
    return summarize(deps.ledger.state(run_id))

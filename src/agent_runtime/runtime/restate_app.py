"""R4：Restate 适配层。

这一层只做三件事：

* 把 ``workflows.run_agent`` 需要的鸭子类型上下文（``run`` / ``promise``）
  映射到 Restate SDK 1.6.0 的 durable ``Context``；
* 提供不联网、不依赖 SMTP 的默认依赖装配（SQLite ledger + 内建工具）；
* 把 ``run_agent`` 注册成一个 Restate ``Workflow``，并导出 ASGI ``app``。

设计边界：业务状态机仍然只有 ``workflows.run_agent`` 一份实现。Restate 与本地
内核（B 方案）共用同一个状态机、同一份 ledger 投影；差异只在“durable 执行”
由谁提供——Restate journal 或 SQLite journal。
"""

from __future__ import annotations

import inspect
import json
import os
from collections.abc import Callable, Mapping
from datetime import timedelta
from typing import Any

from ..audit.db import Database
from ..audit.ledger import SqliteLedger
from ..audit.side_effects import SideEffectStore
from ..config import Config
from ..domain.events import EventType
from ..domain.state import STATUS_WAITING_APPROVAL
from ..llm import estimate_cost
from ..memory.store import SqliteMemoryStore
from ..tools.builtin import BUILTIN_TOOLS
from ..tools.gateway import Gateway, ToolError, call_key
from ..tools.permissions import UserRegistry
from .budget import budget_payload
from .planner import ScriptedPlanner, validate_plan
from .recording import find_matching, record_once
from .steps import StepError, args_digest, resolve_args
from .workflows import RunRequest, RuntimeDeps, summarize

try:  # Restate 是可选依赖；未安装时本模块仍然可以导入，便于契约测试。
    import restate
    from restate import TerminalError, Workflow, select
except ImportError:  # pragma: no cover - 只在未安装 restate 时走到
    restate = None  # type: ignore[assignment]
    TerminalError = None  # type: ignore[assignment,misc]
    Workflow = None  # type: ignore[assignment,misc]
    select = None  # type: ignore[assignment]

__all__ = [
    "AgentRun",
    "RestateDurableContext",
    "agent_run",
    "app",
    "build_deps",
    "endpoint",
    "run_agent_restate",
]


def _jsonable(value: Any) -> Any:
    """把 action 返回值归一化成可写入 Restate journal 的 JSON 值。

    ``record_once`` 返回的是 ``Event`` 数据类；Restate 的 ``DefaultSerde`` 在
    没有返回类型提示时直接 ``json.dumps``，无法序列化 ``Event``。这里采用与
    ``LocalDurableContext`` journal 完全相同的归一化（``default=str``），让同一
    个 action 在两种内核下写出的值语义一致。调用方目前都忽略这些返回值；
    ``plan`` / 工具结果本身是 JSON 兼容的 dict，会被原样保留。
    """

    return json.loads(json.dumps(value, ensure_ascii=False, sort_keys=True, default=str))


class RestateDurableContext:
    """把 ``restate.Context`` 适配成 ``workflows`` 需要的 duck-typed 上下文。

    ``workflows`` 只要求两个方法：

    * ``await ctx.run(name, fn, *args, **kwargs)``：把副作用记入 journal，重放时
      直接返回旧结果；
    * ``await ctx.promise(name, timeout_s=None)``：等待外部 signal，超时抛
      ``TimeoutError``。

    Restate SDK 的 ``Context.run`` 是同步方法且只接受位置参数元组，因此这里把
    任意 ``*args/**kwargs`` 收进闭包，并把协程函数包成 ``async def`` action（SDK
    会直接 await；同步函数仍交给 SDK 的 executor 执行）。
    """

    def __init__(self, ctx: Any) -> None:
        self.ctx = ctx

    async def run(
        self,
        name: str,
        fn: Callable[..., Any],
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        """在 Restate journal 中至多执行一次 ``fn``；重放时返回 journal 值。"""

        if not callable(fn):
            raise TypeError(f"ctx.run 的 action 必须是可调用对象，收到 {type(fn).__name__}")

        if inspect.iscoroutinefunction(fn):
            async def action() -> Any:
                return _jsonable(await fn(*args, **kwargs))

        else:
            def action() -> Any:
                result = fn(*args, **kwargs)
                if inspect.isawaitable(result):
                    raise TypeError(
                        "ctx.run 收到同步函数返回 awaitable；请直接传入协程函数，"
                        "不要用 lambda 包裹 async 函数"
                    )
                return _jsonable(result)

        return await self.ctx.run(name, action)

    async def promise(self, name: str, timeout_s: float | None = None) -> Any:
        """等待 durable promise；有超时则同时等待 durable sleep。

        Restate 的 promise 由外部 signal 唤醒（见 ``AgentRun.approve``）。超时
        必须使用同一上下文里的 durable timer：``select`` 只接受
        ``ServerDurableFuture``，所以传 ``promise.value()`` 而不是 promise 本身。
        """

        promise = self.ctx.promise(name)
        if timeout_s is None:
            return await promise.value()

        seconds = float(timeout_s)
        if seconds < 0:
            raise ValueError(f"timeout_s 不能为负数：{timeout_s}")

        key, value = await select(
            signal=promise.value(),
            timeout=self.ctx.sleep(timedelta(seconds=seconds)),
        )
        if key == "timeout":
            raise TimeoutError(f"durable promise {name!r} 在 {seconds:g} 秒后超时")
        return value


def build_deps(
    config: Config | None = None,
    db_path: str | None = None,
    *,
    planner: Any = None,
    registry: Any = None,
    approval: bool = False,
    slow_seconds: float = 0.0,
    slow_steps: int = 6,
    memory: Any = None,
    skills: Any = None,
) -> RuntimeDeps:
    """装配默认依赖：SQLite ledger + 内建工具 + 脚本规划器。

    ``db_path`` 可以是 ``sqlite:///`` URL，也可以是普通文件路径；为空时使用
    ``config.database_url``。不注册 SMTP、不发起网络请求；``send_email`` 在没有
    SMTP 配置时只会写本地 outbox（与本地内核一致）。

    ``approval=True`` 时使用 ``ScriptedPlanner(with_approval=True)``，第 4 步
    ``send_email`` 会等待审批 promise；``scripts/restate_serve.py`` 通过环境变量
    ``ARV_RESTATE_APPROVAL=1`` 打开它，用于验证 ``AgentRun.approve`` 的真实路径。

    ``slow_seconds > 0`` 时换成长任务计划：``slow_steps`` 步、每步一个
    ``slow_probe`` 工具调用、sleep ``slow_seconds`` 秒，用于在真实 Restate 上
    跑 30 分钟以上的长任务（时间预算与恢复演练）。
    """

    cfg = config or Config.from_env()
    database = Database(db_path or cfg.database_url)
    ledger = SqliteLedger(database)

    # 长任务演练时单步 sleep 可能接近/超过 Gateway 默认的 300 秒超时，
    # 这里按慢工具时长抬高上限（至少留 120 秒余量）。
    gateway = Gateway(
        side_effects=SideEffectStore(database),
        timeout_s=max(300.0, float(slow_seconds) + 120.0),
    )
    for spec in BUILTIN_TOOLS.values():
        gateway.register(spec)
    if slow_seconds > 0:
        gateway.register(_slow_probe_spec())
    # Gateway 默认 allowed 为空；单机/自托管场景放开全部已注册的内建工具。
    # 必须在注册完 slow_probe **之后**再取快照，否则长任务会被权限误拦。
    gateway.allowed = frozenset(gateway.tools)

    if slow_seconds > 0:
        planner = _SlowPlanner(seconds=float(slow_seconds), steps=max(1, int(slow_steps)))
    elif planner is None:
        planner = ScriptedPlanner(with_approval=approval)
    if memory is None and os.environ.get("ARV_RESTATE_MEMORY", "1").strip().lower() not in {
        "0",
        "false",
        "no",
    }:
        memory = SqliteMemoryStore(database)
    if skills is None:
        from .skills import SkillLibrary, default_skills_dir, load_skill_dir

        skills_dir = default_skills_dir()
        skills = SkillLibrary(load_skill_dir(skills_dir)) if skills_dir.is_dir() else SkillLibrary({})
    return RuntimeDeps(
        ledger=ledger,
        gateway=gateway,
        planner=planner,
        approval_timeout_s=float(cfg.approval_timeout_s),
        registry=registry,
        config=cfg,
        memory=memory,
        skills=skills,
    )


def _slow_probe_spec() -> Any:
    """长任务演练用的探针工具：只 sleep，不产生外部副作用。"""

    from ..tools.gateway import ToolSpec

    async def slow_probe(index: int, seconds: float) -> dict[str, Any]:
        import asyncio

        await asyncio.sleep(seconds)
        return {"index": index, "slept_s": seconds}

    return ToolSpec(
        name="slow_probe",
        required=("index", "seconds"),
        side_effect=False,
        fn=slow_probe,
        description="长任务演练探针：sleep 指定秒数后返回，不产生副作用",
    )


class _SlowPlanner:
    """生成 ``slow_steps`` 个 slow_probe 步骤的长任务计划。"""

    def __init__(self, *, seconds: float, steps: int) -> None:
        self._seconds = float(seconds)
        self._steps = int(steps)

    def plan(self, task: str) -> Any:
        from .planner import Plan, Step

        steps = [
            Step(
                f"s{i}",
                tool="slow_probe",
                args={"index": i, "seconds": self._seconds},
            )
            for i in range(1, self._steps + 1)
        ]
        return Plan(steps=steps, model=f"slow-{int(self._seconds)}s", harness="agent-runtime")

    def plan_with_context(self, task: str, context: str, *, user_id: str = "") -> Any:
        return self.plan(task)

    def revise(self, task: str, plan: Any, feedback: str) -> Any:
        return self.plan(task)


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


def _ensure_started(ledger: Any, req: RunRequest, deps: RuntimeDeps) -> dict[str, Any]:
    """幂等地补记“开始执行”事件，并返回计划内容。

    这是 ``plan`` 这个 durable action 的实现体：它可能因重试被再次执行，因此
    所有写账本的动作都必须先查再写（``record_once``）。返回值必须是确定性的：
    已有 ``plan.ready`` 时直接复用其中的计划，而不是重新规划。
    """

    if ledger.state(req.run_id).event_count == 0:
        record_once(
            ledger,
            req.run_id,
            EventType.RUN_CREATED,
            {"task": req.task, "user_id": req.user_id, "org_id": req.org_id},
            actor=req.user_id,
        )
    if ledger.state(req.run_id).fence == 0:
        record_once(
            ledger,
            req.run_id,
            EventType.RUN_CLAIMED,
            {"fence": 1, "worker": "restate"},
            match={"fence": 1},
            actor="restate",
        )

    existing = find_matching(ledger, req.run_id, EventType.PLAN_READY)
    if existing is not None:
        payload = dict(existing.payload)
        return {
            "plan": list(payload.get("plan") or []),
            "model": payload.get("model"),
            "harness": payload.get("harness"),
        }

    planner = deps.planner
    context_parts: list[str] = []
    if deps.memory is not None:
        rendered = deps.memory.format_for_prompt(req.org_id, req.user_id, limit=5)
        if rendered:
            context_parts.append(rendered)
    if deps.skills is not None:
        matched = deps.skills.prompt_block(req.task)
        if matched:
            context_parts.append(matched)
    context = "\n\n".join(context_parts)
    if context and hasattr(planner, "plan_with_context"):
        plan = planner.plan_with_context(req.task, context, user_id=req.user_id)
    else:
        plan = planner.plan(req.task)
    if inspect.isawaitable(plan):
        raise TerminalError(
            "Restate 适配层暂不支持 async planner：规划结果会进入 journal，必须同步且确定性"
        )
    steps = [step.as_dict() for step in plan.steps]
    validate_plan(plan.steps)
    record_once(
        ledger,
        req.run_id,
        EventType.PLAN_READY,
        {
            "plan": steps,
            "model": plan.model,
            "harness": plan.harness,
            "usage": getattr(planner, "last_usage", None) or {},
        },
        actor="planner",
    )
    return {
        "plan": steps,
        "model": plan.model,
        "harness": plan.harness,
        "usage": getattr(planner, "last_usage", None) or {},
    }


async def _await_approval(
    adapter: RestateDurableContext,
    ledger: Any,
    run_id: str,
    step_id: str,
    action: str,
    timeout_s: float,
) -> bool:
    """等待审批 durable promise，并把请求/结果写进审计账本。

    这里**不**根据账本里是否已有审批来决定控制流——控制流必须只由 journal 决定。
    重复执行时 ``record_once`` 会跳过重复事件，``promise`` 重放时直接拿到已记录
    的决议。
    """

    record_once(
        ledger,
        run_id,
        EventType.APPROVAL_REQUESTED,
        {"step_id": step_id, "action": action, "risk": "medium"},
        match={"step_id": step_id},
        actor="runtime",
    )
    try:
        payload = await adapter.promise(f"approve:{step_id}", timeout_s)
        approved = str(payload.get("decision") or "") == "approved"
        by = str(payload.get("by") or "unknown")
        note = str(payload.get("note") or "")
    except TimeoutError:
        approved = False
        by = "timeout"
        note = "审批超时未审批，系统自动拒绝"

    record_once(
        ledger,
        run_id,
        EventType.APPROVAL_RESOLVED,
        {
            "step_id": step_id,
            "decision": "approved" if approved else "rejected",
            "by": by,
            "note": note,
        },
        match={"step_id": step_id},
        actor="user",
    )
    return approved


async def _execute_tool_step(
    adapter: RestateDurableContext,
    deps: RuntimeDeps,
    run_id: str,
    step: Mapping[str, Any],
    args: Mapping[str, Any],
) -> Any:
    """执行一个工具步骤；返回工具结果，或在拒绝/失败时返回 ``None``。

    工具异常会被包成 ``{"ok": False}`` 的 journal 值，避免 Restate 对确定性失败
    反复重试；真正的进程崩溃（``WorkerCrash``）仍然向上抛，由 Restate 重放。
    """

    step_id = str(step["step_id"])
    tool = str(step["tool"])

    def intent_action() -> dict[str, Any]:
        key = call_key(run_id, step_id, tool, args)
        record_once(
            deps.ledger,
            run_id,
            EventType.TOOL_INTENT,
            {
                "step_id": step_id,
                "tool": tool,
                "call_key": key,
                "args_digest": args_digest(args),
            },
            match={"step_id": step_id},
            actor="runtime",
        )
        return {"call_key": key}

    key_payload = await adapter.run(f"intent:{step_id}", intent_action)
    key = str(key_payload["call_key"])

    if step.get("requires_approval"):
        approved = await _await_approval(
            adapter,
            deps.ledger,
            run_id,
            step_id,
            tool,
            deps.approval_timeout_s,
        )
        if not approved:
            record_once(
                deps.ledger,
                run_id,
                EventType.RUN_CANCELLED,
                {"reason": "approval_rejected", "step_id": step_id},
                actor="runtime",
            )
            return None

    async def call_action() -> dict[str, Any]:
        try:
            result = await deps.gateway.invoke(tool, args, idempotency_key=key)
        except (ToolError, PermissionError) as exc:
            # 权限拒绝、参数错误、超时都是**确定性失败**：必须记成可重放的
            # journal 值（ok=False），否则 Restate 会把异常当作瞬时故障无限
            # 重试，整个 run 卡在 call 步骤上。
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "result": result}

    outcome = await adapter.run(f"call:{step_id}", call_action)
    if not outcome.get("ok"):
        error = str(outcome.get("error") or "工具执行失败")
        record_once(
            deps.ledger,
            run_id,
            EventType.STEP_FAILED,
            {"step_id": step_id, "error": error},
            match={"step_id": step_id},
            actor="runtime",
        )
        record_once(
            deps.ledger,
            run_id,
            EventType.RUN_FAILED,
            {"error": error, "step_id": step_id},
            actor="runtime",
        )
        return None

    result = outcome["result"]

    def result_action() -> Any:
        record_once(
            deps.ledger,
            run_id,
            EventType.TOOL_RESULT,
            {"step_id": step_id, "call_key": key, "result": result},
            match={"step_id": step_id},
            actor="runtime",
        )
        record_once(
            deps.ledger,
            run_id,
            EventType.STEP_COMPLETED,
            {"step_id": step_id, "result": result},
            match={"step_id": step_id},
            actor="runtime",
        )
        return result

    return await adapter.run(f"result:{step_id}", result_action)


def _restate_budget_stop(deps: RuntimeDeps, run_id: str) -> dict[str, Any] | None:
    """Restate 入口的时长熔断：与本地内核共用同一判定函数与事件。"""
    envelope = getattr(getattr(deps, "config", None), "envelope", None)
    limit = getattr(envelope, "max_run_seconds", 0)
    payload = budget_payload(deps.ledger, run_id, limit)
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
    return _with_usage(deps.ledger, run_id, summarize(deps.ledger.state(run_id)))


def _with_usage(ledger: Any, run_id: str, summary: dict[str, Any]) -> dict[str, Any]:
    """把 plan.ready 里记录的 token 用量补进摘要（没有就不加字段）。"""
    for event in reversed(ledger.read(run_id)):
        if event.type == EventType.PLAN_READY:
            usage = (event.payload or {}).get("usage")
            if isinstance(usage, dict) and usage:
                summary["usage"] = dict(usage)
                cost = estimate_cost(summary["usage"])
                if cost is not None:
                    summary["cost_usd"] = cost
            break
    return summary


async def run_agent_restate(ctx: Any, req: RunRequest, deps: RuntimeDeps) -> dict[str, Any]:
    """在 Restate 上下文中执行状态机，且**控制流只由 journal 决定**。

    与本地 ``run_agent`` 的关键差异：本地内核允许“看账本投影决定从哪继续”，
    但 Restate 会在重试时重放代码路径，任何“这次是否调用 ctx.run”的分支如果
    依赖账本（而账本又可能比 journal 多走一步），就会触发
    ``570 Found a mismatch between the code paths``。因此这里：

    * ``plan``、``intent:<sid>``、``call:<sid>``、``result:<sid>`` 对每个计划步骤
      都以固定顺序调用，重放时由 journal 命中；
    * 账本写入全部包在 durable action 或 ``record_once`` 里，只做幂等补记，
      不参与分支判断；
    * 计划本身来自 journal/账本中的 ``plan.ready``，重放时不会重新规划。

    允许传入原始 ``restate.Context`` 或已经包好的 ``RestateDurableContext``。
    """

    adapter = ctx if isinstance(ctx, RestateDurableContext) else RestateDurableContext(ctx)
    if deps.registry is not None:
        user = deps.registry.authenticate(req.token)
        if user is None:
            return {
                "run_id": req.run_id,
                "status": "rejected",
                "error": "token 无效或缺失：Restate 入口已启用用户文件鉴权",
            }
        if req.org_id and req.org_id != user.org_id:
            return {
                "run_id": req.run_id,
                "status": "rejected",
                "error": f"请求组织 {req.org_id!r} 与 token 所属组织 {user.org_id!r} 不一致",
            }
        req.user_id = user.id
        req.org_id = user.org_id
    plan_payload = await adapter.run(
        "plan", lambda: _ensure_started(deps.ledger, req, deps)
    )
    # 计划以审计账本中的 plan.ready 为准：它由同一个 durable action 幂等写入，
    # 重放时即使 journal 值形状异常，也不会让控制流分叉。
    planned = find_matching(deps.ledger, req.run_id, EventType.PLAN_READY)
    if planned is not None:
        steps = list((planned.payload or {}).get("plan") or [])
    elif isinstance(plan_payload, Mapping):
        steps = list(plan_payload.get("plan") or [])
    else:
        steps = []
    results: dict[str, Any] = {}

    for raw_step in steps:
        step = dict(raw_step)
        step_id = str(step["step_id"])
        if step.get("kind") == "finalize":

            def finalize_action(step_id: str = step_id) -> dict[str, Any]:
                record_once(
                    deps.ledger,
                    req.run_id,
                    EventType.STEP_COMPLETED,
                    {"step_id": step_id, "result": {"final": True}},
                    match={"step_id": step_id},
                    actor="runtime",
                )
                return {"final": True}

            results[step_id] = await adapter.run(f"result:{step_id}", finalize_action)
            stopped = _restate_budget_stop(deps, req.run_id)
            if stopped is not None:
                return stopped
            continue

        try:
            args = resolve_args(step.get("args") or {}, results)
        except StepError as exc:
            # 参数解析失败是确定性错误，必须在 durable 段外落账后退出；
            # 否则 Restate 会把它当瞬时故障无限重试，账本里连一条 run.failed 都没有。
            record_once(
                deps.ledger,
                req.run_id,
                EventType.RUN_FAILED,
                {"error": str(exc)[:2000], "step_id": step_id},
                match={"step_id": step_id},
                actor="runtime",
            )
            return _with_usage(deps.ledger, req.run_id, summarize(deps.ledger.state(req.run_id)))
        result = await _execute_tool_step(adapter, deps, req.run_id, step, args)
        if result is None and deps.ledger.state(req.run_id).is_terminal:
            return _with_usage(deps.ledger, req.run_id, summarize(deps.ledger.state(req.run_id)))
        results[step_id] = result
        stopped = _restate_budget_stop(deps, req.run_id)
        if stopped is not None:
            return stopped

    record_once(
        deps.ledger,
        req.run_id,
        EventType.RUN_COMPLETED,
        {"steps_total": len(steps)},
        actor="runtime",
    )
    return _with_usage(deps.ledger, req.run_id, summarize(deps.ledger.state(req.run_id)))


def _validate_approve(
    ledger: Any, run_id: str, step_id: str, payload: Mapping[str, Any]
) -> dict[str, Any]:
    """审批前置校验：run 必须真实处在等待该步骤审批的状态。

    本地入口有 token/角色/组织校验；Restate 入口若只解析 promise，任何能访问
    ingress 的人都能提前写入批准（promise 会持久化到 workflow 走到闸门）。
    这里至少把"状态 + 步骤 + 组织"对齐，身份鉴权仍由部署层负责并在文档里写明。
    """
    if not str(payload.get("by") or "").strip():
        raise TerminalError("approve 请求缺少 by（审批人标识）")
    try:
        state = ledger.state(run_id)
    except KeyError as exc:
        raise TerminalError(f"run {run_id!r} 不存在，不能审批") from exc
    if state.status != STATUS_WAITING_APPROVAL:
        raise TerminalError(f"run 当前状态为 {state.status}，没有待审批的步骤")
    pending = state.pending_approval
    if pending is None or pending != step_id:
        raise TerminalError(f"步骤 {step_id!r} 不是当前待审批步骤（pending={pending!r}）")
    org_id = str(payload.get("org_id") or "")
    if org_id and org_id != state.org_id:
        raise TerminalError(f"审批人组织 {org_id!r} 与 run 的组织 {state.org_id!r} 不一致")
    return state


if restate is not None:
    class AgentRun(Workflow):
        """Restate Workflow：``run`` 主 handler + ``approve`` 审批 signal。"""

        def __init__(self, config: Config | None = None, *, deps: RuntimeDeps | None = None) -> None:
            super().__init__("AgentRun")
            self._config = config or Config.from_env()
            self._deps = deps
            # Restate 1.6.0 的绑定方式：在实例上把 Workflow 装饰器应用到方法。
            self.run = self.main()(self.run)  # type: ignore[method-assign]
            self.approve = self.handler()(self.approve)  # type: ignore[method-assign]

        def dependencies(self) -> RuntimeDeps:
            """惰性装配依赖，避免仅导入模块就创建数据库连接。"""

            if self._deps is None:
                approval = os.environ.get("ARV_RESTATE_APPROVAL", "").strip().lower() in {
                    "1",
                    "true",
                    "yes",
                }
                slow_seconds = _env_float("ARV_RESTATE_SLOW_SECONDS", 0.0)
                slow_steps = _env_int("ARV_RESTATE_SLOW_STEPS", 6)
                users_file = os.environ.get("ARV_RESTATE_USERS") or os.environ.get("ARV_USERS_FILE")
                registry = (
                    UserRegistry.load(users_file)
                    if users_file and os.path.exists(users_file)
                    else None
                )
                self._deps = build_deps(
                    self._config,
                    approval=approval,
                    slow_seconds=slow_seconds,
                    slow_steps=slow_steps,
                    registry=registry,
                )
            return self._deps

        async def run(  # type: ignore[override]
            self, ctx: Any, req: dict[str, Any]
        ) -> dict[str, Any]:
            if not isinstance(req, Mapping):
                raise TerminalError("run 请求必须是 JSON object")

            run_id = str(req.get("run_id") or "").strip()
            task = str(req.get("task") or "").strip()
            if not run_id or not task:
                raise TerminalError("run 请求缺少非空的 run_id 或 task")

            # Restate 以 workflow key 隔离 promise；run_id 必须与 key 一致，否则
            # approve 会解析到另一个 key 下的 promise。
            key_fn = getattr(ctx, "key", None)
            if callable(key_fn):
                key = str(key_fn() or "").strip()
                if key and key != run_id:
                    raise TerminalError(
                        f"run_id {run_id!r} 与 Restate workflow key {key!r} 不一致"
                    )

            request = RunRequest(
                run_id=run_id,
                task=task,
                user_id=str(req.get("user_id") or "restate"),
                org_id=str(req.get("org_id") or self._config.org_id),
                token=str(req.get("token") or ""),
            )
            return await run_agent_restate(ctx, request, self.dependencies())

        async def approve(  # type: ignore[override]
            self, ctx: Any, payload: dict[str, Any]
        ) -> dict[str, Any]:
            """把审批结果解析为 ``approve:<step_id>`` durable promise。

            由 ``restate`` 以 workflow key 路由到同一个 AgentRun 实例；promise
            在 ``run_agent`` 的审批处等待，从而实现“人审挂起、signal 唤醒”。
            """

            if not isinstance(payload, Mapping):
                raise TerminalError("approve 请求必须是 JSON object")

            step_id = str(payload.get("step_id") or "").strip()
            decision = str(payload.get("decision") or "approved").strip()
            if not step_id:
                raise TerminalError("approve 请求缺少 step_id")
            if decision not in {"approved", "rejected"}:
                raise TerminalError(f"approve decision 只能是 approved/rejected：{decision!r}")

            key_fn = getattr(ctx, "key", None)
            run_id = str(payload.get("run_id") or "").strip()
            if not run_id and callable(key_fn):
                run_id = str(key_fn() or "").strip()
            if not run_id:
                raise TerminalError("approve 请求缺少 run_id（或无法从 workflow key 推断）")

            deps = self.dependencies()
            state = _validate_approve(deps.ledger, run_id, step_id, payload)
            if deps.registry is not None:
                token = str(payload.get("token") or "")
                user = deps.registry.authenticate(token)
                if user is None:
                    raise TerminalError("token 无效或缺失：Restate 审批已启用用户文件鉴权")
                if user.org_id != state.org_id:
                    raise TerminalError(
                        f"审批人组织 {user.org_id!r} 与 run 的组织 {state.org_id!r} 不一致"
                    )
                if not deps.registry.can_approve(user):
                    raise TerminalError(f"用户 {user.id} 的角色 {user.role} 无权审批")
                payload = {**payload, "by": user.id, "org_id": user.org_id}

            signal_name = f"approve:{step_id}"
            promise = ctx.promise(signal_name)
            await promise.resolve(dict(payload))
            return {"step_id": step_id, "decision": decision, "signal": signal_name}


    agent_run = AgentRun()
    app = restate.app([agent_run])
    # 同时导出 ``endpoint``，方便不同部署脚本按习惯引用。
    endpoint = app
else:  # pragma: no cover - 未安装 restate 时
    AgentRun = None  # type: ignore[assignment,misc]
    agent_run = None
    app = None
    endpoint = None

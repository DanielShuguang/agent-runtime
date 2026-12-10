"""状态投影：``fold(events) -> RunState``。**纯函数，零 IO。**

这是本项目的"读模型"。同一串事件在任何机器上折叠都必须得到相同状态——
评测（第 6 条需求）与崩溃恢复都依赖这个性质。

规格与不变量见 ``docs/02-event-model.md``。

[carried from v1] 沿用 ``agent_runtime/domain/state.py`` 的折叠语义，删去租约与心跳状态
（这两者已下沉到 Restate，见 ADR-005）。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from .events import Event, EventType, InvariantError

# ---- run 状态 ---------------------------------------------------------------

STATUS_QUEUED = "queued"
STATUS_RUNNING = "running"
STATUS_WAITING_APPROVAL = "waiting_approval"
STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"
STATUS_CANCELLED = "cancelled"

# ---- 单步状态 ---------------------------------------------------------------

STEP_PENDING = "pending"
STEP_RUNNING = "running"
STEP_AWAITING_APPROVAL = "awaiting_approval"
STEP_DONE = "done"
STEP_FAILED = "failed"


@dataclass(slots=True)
class StepState:
    """一个步骤的投影状态。``kind`` 为 ``tool`` 或 ``finalize``。"""

    step_id: str
    kind: str
    tool: str | None = None
    args: Mapping[str, Any] = field(default_factory=dict)
    requires_approval: bool = False
    status: str = STEP_PENDING
    attempts: int = 0
    call_key: str | None = None
    result: Mapping[str, Any] | None = None
    error: str | None = None


@dataclass(slots=True)
class ApprovalState:
    """一次人工放行的投影。``decision`` 为 ``approved`` / ``rejected`` / ``None``。"""

    step_id: str
    action: str
    risk: str = "medium"
    requested_by: str = "system"
    decision: str | None = None
    resolved_by: str | None = None
    note: str | None = None


@dataclass(slots=True)
class RunState:
    """一个 run 的完整投影。所有字段都由事件推导，不允许外部直接赋值。"""

    run_id: str
    task: str = ""
    user_id: str = ""
    org_id: str = ""
    status: str = STATUS_QUEUED
    plan: list[Mapping[str, Any]] | None = None
    steps: dict[str, StepState] = field(default_factory=dict)
    approvals: dict[str, ApprovalState] = field(default_factory=dict)
    fence: int = 0
    last_seq: int = 0
    event_count: int = 0
    #: 有 intent 无 result 的调用（崩溃恢复的第一判据）
    in_flight: dict[str, Mapping[str, Any]] = field(default_factory=dict)
    results: dict[str, Mapping[str, Any]] = field(default_factory=dict)
    budget_exceeded: str | None = None

    # ---- 派生属性 ---------------------------------------------------------

    @property
    def is_terminal(self) -> bool:
        return self.status in (STATUS_COMPLETED, STATUS_FAILED, STATUS_CANCELLED)

    @property
    def orphan_intents(self) -> list[str]:
        """有意图无结果的 call_key。恢复时**必须先对账**，不能盲目重放（docs/02）。"""
        return sorted(self.in_flight)

    @property
    def pending_approval(self) -> str | None:
        """尚未决断的审批 step_id；``None`` 表示没有挂起。"""
        for step_id, approval in self.approvals.items():
            if approval.decision is None:
                return step_id
        return None

    def next_step(self) -> StepState | None:
        """按计划顺序取第一个待执行步骤。"""
        if not self.plan:
            return None
        for entry in self.plan:
            step = self.steps.get(entry["step_id"])
            if step is not None and step.status == STEP_PENDING:
                return step
        return None

    @property
    def tool_calls(self) -> int:
        return len(self.results)


# ---- 折叠 -------------------------------------------------------------------


def fold(events: Iterable[Event]) -> RunState:
    """把事件流折叠成状态。空流返回一个无主状态（``run_id`` 由调用方补）。"""
    state: RunState | None = None
    for event in events:
        if state is None:
            state = RunState(run_id=event.run_id)
        if event.run_id != state.run_id:
            raise InvariantError(f"事件流混入了其他 run：{event.run_id} != {state.run_id}")
        apply(state, event)
    return state if state is not None else RunState(run_id="")


def apply(state: RunState, event: Event) -> RunState:
    """应用一条事件。**就地修改并返回**，仅供 :func:`fold` 与测试使用。"""
    if state.is_terminal:
        raise InvariantError(
            f"{state.run_id} 已终止（{state.status}），不得再追加 {event.type}（I6）"
        )
    if event.seq != state.last_seq + 1:
        raise InvariantError(f"seq 不连续：期望 {state.last_seq + 1}，实际 {event.seq}（I1）")
    handler = _HANDLERS.get(event.type)
    if handler is None:  # pragma: no cover - 由 Event 的类型校验兜住
        raise InvariantError(f"没有处理 {event.type} 的折叠器")
    handler(state, event)
    state.last_seq = event.seq
    state.event_count += 1
    return state


# ---- 各事件的处理 ------------------------------------------------------------


def _payload(event: Event) -> Mapping[str, Any]:
    return event.payload


def _on_run_created(state: RunState, event: Event) -> None:
    p = _payload(event)
    state.task = str(p.get("task", ""))
    state.user_id = str(p.get("user_id", ""))
    state.org_id = str(p.get("org_id", ""))
    state.status = STATUS_QUEUED


def _on_run_claimed(state: RunState, event: Event) -> None:
    fence = int(_payload(event).get("fence", 0))
    if fence <= state.fence:
        raise InvariantError(f"fence 必须单调递增：{fence} <= {state.fence}（I8）")
    state.fence = fence
    state.status = STATUS_RUNNING


def _on_plan_ready(state: RunState, event: Event) -> None:
    plan = list(_payload(event).get("plan", []))
    state.plan = plan
    for entry in plan:
        step_id = entry["step_id"]
        if step_id in state.steps:
            raise InvariantError(f"步骤重复定义：{step_id}")
        state.steps[step_id] = StepState(
            step_id=step_id,
            kind=entry.get("kind", "tool"),
            tool=entry.get("tool"),
            args=dict(entry.get("args") or {}),
            requires_approval=bool(entry.get("requires_approval", False)),
        )
    state.status = STATUS_RUNNING


def _on_plan_revised(state: RunState, event: Event) -> None:
    p = _payload(event)
    revised = list(p.get("plan", []))
    # 已完成的步骤不允许改；只允许对尚未执行的部分重排
    done = {sid for sid, s in state.steps.items() if s.status != STEP_PENDING}
    for entry in revised:
        if entry["step_id"] in done:
            raise InvariantError(f"不能修改已执行步骤：{entry['step_id']}")
    state.plan = revised
    for entry in revised:
        state.steps.setdefault(
            entry["step_id"],
            StepState(
                step_id=entry["step_id"],
                kind=entry.get("kind", "tool"),
                tool=entry.get("tool"),
                args=dict(entry.get("args") or {}),
                requires_approval=bool(entry.get("requires_approval", False)),
            ),
        )


def _step(state: RunState, event: Event) -> StepState:
    step_id = str(_payload(event).get("step_id", ""))
    step = state.steps.get(step_id)
    if step is None:
        raise InvariantError(f"未知步骤 {step_id}（{event.type}）")
    return step


def _on_step_started(state: RunState, event: Event) -> None:
    step = _step(state, event)
    step.status = STEP_RUNNING
    step.attempts += 1
    state.status = STATUS_RUNNING


def _on_tool_intent(state: RunState, event: Event) -> None:
    p = _payload(event)
    call_key = str(p.get("call_key", ""))
    if not call_key:
        raise InvariantError("tool.intent 必须带 call_key")
    if call_key in state.results:
        raise InvariantError(f"{call_key} 已有结果，不能再次发起意图（I5）")
    state.in_flight[call_key] = p
    step = _step(state, event)
    step.call_key = call_key
    step.status = STEP_RUNNING


def _on_tool_result(state: RunState, event: Event) -> None:
    p = _payload(event)
    call_key = str(p.get("call_key", ""))
    # 先判重复（I5）再判缺意图（I4）：顺序反了会把"重复结果"误报成"没有意图"，
    # 恢复时最容易踩的就是这条——错误信息错了，排查方向就错了。
    if call_key in state.results:
        raise InvariantError(f"{call_key} 重复的 tool.result（I5）")
    if call_key not in state.in_flight:
        raise InvariantError(f"{call_key} 没有对应的 tool.intent（I4）")
    state.results[call_key] = p
    state.in_flight.pop(call_key, None)


def _on_step_completed(state: RunState, event: Event) -> None:
    step = _step(state, event)
    step.status = STEP_DONE
    step.result = dict(_payload(event).get("result") or {})
    step.error = None


def _on_step_failed(state: RunState, event: Event) -> None:
    step = _step(state, event)
    step.status = STEP_FAILED
    step.error = str(_payload(event).get("error", "unknown"))


def _on_approval_requested(state: RunState, event: Event) -> None:
    p = _payload(event)
    step = _step(state, event)
    step.status = STEP_AWAITING_APPROVAL
    state.approvals[step.step_id] = ApprovalState(
        step_id=step.step_id,
        action=str(p.get("action", step.tool or step.kind)),
        risk=str(p.get("risk", "medium")),
        requested_by=event.actor,
    )
    state.status = STATUS_WAITING_APPROVAL


def _on_approval_resolved(state: RunState, event: Event) -> None:
    p = _payload(event)
    step = _step(state, event)
    approval = state.approvals.get(step.step_id)
    if approval is None:
        raise InvariantError(f"{step.step_id} 没有待决的审批（I7）")
    if approval.decision is not None:
        raise InvariantError(f"{step.step_id} 的审批已决断，不能重复（I7）")
    decision = str(p.get("decision", ""))
    if decision not in ("approved", "rejected"):
        raise InvariantError(f"非法审批结论：{decision}")
    approval.decision = decision
    approval.resolved_by = str(p.get("by", event.actor))
    approval.note = p.get("note")
    step.status = STEP_PENDING if decision == "approved" else STEP_FAILED
    state.status = STATUS_RUNNING


def _on_budget_exceeded(state: RunState, event: Event) -> None:
    state.budget_exceeded = str(_payload(event).get("kind", "unknown"))


def _on_run_completed(state: RunState, event: Event) -> None:
    state.status = STATUS_COMPLETED


def _on_run_failed(state: RunState, event: Event) -> None:
    state.status = STATUS_FAILED


def _on_run_cancelled(state: RunState, event: Event) -> None:
    state.status = STATUS_CANCELLED


_HANDLERS = {
    EventType.RUN_CREATED: _on_run_created,
    EventType.RUN_CLAIMED: _on_run_claimed,
    EventType.PLAN_READY: _on_plan_ready,
    EventType.PLAN_REVISED: _on_plan_revised,
    EventType.STEP_STARTED: _on_step_started,
    EventType.TOOL_INTENT: _on_tool_intent,
    EventType.TOOL_RESULT: _on_tool_result,
    EventType.STEP_COMPLETED: _on_step_completed,
    EventType.STEP_FAILED: _on_step_failed,
    EventType.APPROVAL_REQUESTED: _on_approval_requested,
    EventType.APPROVAL_RESOLVED: _on_approval_resolved,
    EventType.BUDGET_EXCEEDED: _on_budget_exceeded,
    EventType.RUN_COMPLETED: _on_run_completed,
    EventType.RUN_FAILED: _on_run_failed,
    EventType.RUN_CANCELLED: _on_run_cancelled,
}

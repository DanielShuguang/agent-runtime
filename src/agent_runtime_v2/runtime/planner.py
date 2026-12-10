"""规划器：把任务拆成步骤。

两个实现：
- :class:`ScriptedPlanner`：**确定性**替身，用于测试与崩溃演练（不依赖网络与模型）。
- :class:`LLMPlanner`：真模型，M1 实现。

约定：计划必须是**强校验通过**的，非法计划一律拒绝，不允许"尽力而为"地执行。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from ..domain.events import InvariantError

VALID_KINDS = ("tool", "finalize")


@dataclass(frozen=True, slots=True)
class Step:
    """计划中的一步。``args`` 里可以放 ``{"$from": "s1", "path": "a.b.0.c"}`` 引用前序结果。"""

    step_id: str
    kind: str = "tool"
    tool: str | None = None
    args: Mapping[str, Any] = field(default_factory=dict)
    requires_approval: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "kind": self.kind,
            "tool": self.tool,
            "args": dict(self.args),
            "requires_approval": self.requires_approval,
        }


@dataclass(slots=True)
class Plan:
    steps: list[Step]
    model: str = "scripted"
    harness: str = "agent-runtime-v2"

    def as_dict(self) -> dict[str, Any]:
        return {
            "steps": [s.as_dict() for s in self.steps],
            "model": self.model,
            "harness": self.harness,
        }


def validate_plan(steps: Sequence[Step], *, max_steps: int = 100) -> None:
    """强校验。任何一条不满足都抛 :class:`InvariantError`。

    注意 ``$from`` 引用**只能作为某个参数的值**，不能整体替代 ``args``——
    v1 在这里踩过坑（``{"$from": ...}`` 整体替换导致 ``missing args ['url']``）。
    """
    if not steps:
        raise InvariantError("计划不能为空")
    if len(steps) > max_steps:
        raise InvariantError(f"计划步数 {len(steps)} 超过上限 {max_steps}")
    seen: set[str] = set()
    for step in steps:
        if not step.step_id:
            raise InvariantError("step_id 不能为空")
        if step.step_id in seen:
            raise InvariantError(f"step_id 重复：{step.step_id}")
        seen.add(step.step_id)
        if step.kind not in VALID_KINDS:
            raise InvariantError(f"未知步骤类型：{step.kind}")
        if step.kind == "tool" and not step.tool:
            raise InvariantError(f"{step.step_id} 是 tool 步但没有工具名")
        if not isinstance(step.args, Mapping):
            raise InvariantError(f"{step.step_id} 的 args 必须是字典")
        if "$from" in step.args:
            raise InvariantError(
                f"{step.step_id} 的 args 整体是一个 $from 引用；"
                "引用只能作为某个参数的值（见 docs 与 v1 的踩坑记录）"
            )


class Planner(Protocol):
    def plan(self, task: str, *, user_id: str = "") -> Plan: ...


class ScriptedPlanner:
    """确定性计划器：搜索 → 抓取 → 摘要 → 发邮件（可选审批）→ 收尾。"""

    def __init__(self, *, with_approval: bool = False) -> None:
        self._with_approval = with_approval

    def plan(self, task: str, *, user_id: str = "") -> Plan:
        steps = [
            Step("s1", tool="web_search", args={"query": task}),
            Step("s2", tool="fetch_page", args={"url": {"$from": "s1", "path": "items.0.url"}}),
            Step("s3", tool="summarize", args={"text": {"$from": "s2", "path": "text"}}),
            Step(
                "s4",
                tool="send_email",
                args={"to": "user@example.com", "body": {"$from": "s3", "path": "summary"}},
                requires_approval=self._with_approval,
            ),
            Step("s5", kind="finalize"),
        ]
        validate_plan(steps)
        return Plan(steps=steps)


class LLMPlanner:
    """真模型规划器。

    TODO(M1): 实现要点
      1. 输出结构化 JSON（受 ``validate_plan`` 约束），非法则携带错误重试一次；
      2. 重试仍失败 → 抛 ``PlanRejected``，由 workflow 落 ``run.failed``（不要静默降级）；
      3. 记录 ``model`` / ``harness`` 到 ``plan.ready``，这是评测可比的元数据；
      4. 支持 ``revise(plan, feedback)`` → ``plan.revised``（只能改未执行的步骤）。
    """

    def __init__(self, model: str, *, temperature: float = 0.0) -> None:
        self.model = model
        self.temperature = temperature

    def plan(self, task: str, *, user_id: str = "") -> Plan:
        raise NotImplementedError("M1：真模型 planner 待实现")

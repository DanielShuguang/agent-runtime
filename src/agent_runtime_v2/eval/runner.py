"""评测 runner：同一批任务，跑多个 (model, harness) 组合，产出可比矩阵。

**这是第 6 条需求的唯一落点**：如果 harness 不可替换，测出来的只是"我这个应用"的水平。
所以核心设计是一个只有三个方法的 :class:`HarnessAdapter`——多一个方法，就多一处
"换 harness 时要改 runner"的耦合。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass(frozen=True, slots=True)
class Task:
    """评测任务。``expect`` 是期望产物，``scorer`` 决定怎么判分。"""

    task_id: str
    prompt: str
    expect: Mapping[str, Any] = field(default_factory=dict)
    tags: tuple[str, ...] = ()
    timeout_s: int = 1800


@dataclass(slots=True)
class RunResult:
    """一次运行的结果向量（8 个指标，见 docs/05）。"""

    task_id: str
    ok: bool
    final_output: Mapping[str, Any] = field(default_factory=dict)
    wall_clock_s: float = 0.0
    steps: int = 0
    tool_calls: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    resume_count: int = 0
    approval_hops: int = 0
    error: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "ok": self.ok,
            "wall_clock_s": round(self.wall_clock_s, 3),
            "steps": self.steps,
            "tool_calls": self.tool_calls,
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "cost_usd": round(self.cost_usd, 4),
            "resume_count": self.resume_count,
            "approval_hops": self.approval_hops,
            "error": self.error,
        }


class HarnessAdapter(Protocol):
    """**只有三个方法**。这是可替换性的关键约束。"""

    name: str

    async def run(self, task: Task) -> RunResult: ...

    async def cancel(self, task_id: str) -> None: ...


async def compare(
    tasks: Sequence[Task],
    adapters: Sequence[HarnessAdapter],
    *,
    repeats: int = 1,
    seed: int = 0,
) -> list[dict[str, Any]]:
    """跑矩阵并汇总。

    TODO(M7) 实现要点：
      - 每个 (task, adapter) 跑 ``repeats`` 次，固定 ``seed`` 与模型版本，报告里写明；
      - 失败也要计入（``ok=False``），不能把超时/崩溃的样本剔除——那会系统性高估；
      - 输出长表，一行一个样本，便于下游做置信区间（n≥3 才谈"更快"）。
    """
    raise NotImplementedError("M7：评测 runner 待实现")

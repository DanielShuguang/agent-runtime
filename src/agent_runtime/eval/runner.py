"""评测 runner：同一批任务，跑多个 (model, harness) 组合，产出可比矩阵。

**这是第 6 条需求的唯一落点**：如果 harness 不可替换，测出来的只是"我这个应用"的水平。
所以核心设计是一个只有三个方法的 :class:`HarnessAdapter`——多一个方法，就多一处
"换 harness 时要改 runner"的耦合。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

ScorerFn = Callable[[Mapping[str, Any], Mapping[str, Any]], float]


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
    #: 恢复是否成功；``None`` 表示本次评测没有覆盖崩溃恢复，不能当成 0%。
    recovery_success: bool | None = None
    # 向后兼容的新增字段：必须保留默认值，老的构造调用不用改。
    duplicate_side_effects: int = 0
    audit_complete: bool = True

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
            "recovery_success": self.recovery_success,
            "error": self.error,
            "duplicate_side_effects": self.duplicate_side_effects,
            "audit_complete": self.audit_complete,
        }


class AdapterError(RuntimeError):
    """适配器自身故障（配置错误、协议不兼容等），与"被评测任务失败"区分开。"""


class HarnessAdapter(Protocol):
    """**只有三个方法**。这是可替换性的关键约束。"""

    name: str

    async def run(self, task: Task) -> RunResult: ...

    async def cancel(self, task_id: str) -> None: ...


def _task_dict(task: Task) -> dict[str, Any]:
    """把 Task 摊平成打分器可直接消费的映射。

    ``expect`` 里的字段（answer/patterns 等）同时放在顶层，便于 ``exact_match``
    这类现成打分器直接使用；原始 ``expect`` 仍保留在 ``expect`` 键下。
    """

    payload: dict[str, Any] = dict(task.expect)
    payload.update(
        {
            "task_id": task.task_id,
            "prompt": task.prompt,
            "expect": dict(task.expect),
            "tags": list(task.tags),
            "timeout_s": task.timeout_s,
        }
    )
    return payload


async def _run_sample(
    adapter: HarnessAdapter,
    task: Task,
    repeat: int,
    seed: int,
    semaphore: asyncio.Semaphore,
    scorer: ScorerFn | None,
) -> dict[str, Any]:
    """跑一个样本并压成一行长表记录。异常一律转成失败样本，不剔除。"""

    async with semaphore:
        try:
            result = await adapter.run(task)
        except Exception as exc:  # noqa: BLE001 - 评测必须把任何失败变成可统计的样本
            # harness 根本没跑起来：不能把默认值 True 当成"审计完整"。
            result = RunResult(
                task_id=task.task_id,
                ok=False,
                error=f"{type(exc).__name__}: {exc}",
                audit_complete=False,
            )

    row: dict[str, Any] = {
        "adapter": adapter.name,
        "task_id": task.task_id,
        "repeat": repeat,
        "seed": seed,
    }
    row.update(result.as_dict())
    # 以任务自己的 id 为准，避免适配器返回的 task_id 串行。
    row["task_id"] = task.task_id
    if scorer is not None:
        try:
            row["score"] = float(scorer(_task_dict(task), dict(result.final_output)))
        except Exception as exc:  # noqa: BLE001 - 打分器异常同样不能终止整轮评测
            # 打分失败按 0 分计入，同时保留原因供排查；否则一个 judge 超时会让
            # 整个对照矩阵无结果（见 tests/test_eval.py 的 scorer 异常用例）。
            row["score"] = 0.0
            row["scorer_error"] = f"{type(exc).__name__}: {exc}"
    return row


async def compare(
    tasks: Sequence[Task],
    adapters: Sequence[HarnessAdapter],
    *,
    repeats: int = 1,
    seed: int = 0,
    concurrency: int = 4,
    scorer: ScorerFn | None = None,
) -> list[dict[str, Any]]:
    """跑矩阵并汇总。

    - 每个 ``(task, adapter)`` 跑 ``repeats`` 次（``repeat`` 从 0 开始），固定 ``seed``；
    - 用 ``Semaphore`` 限制并发，``concurrency`` 只影响调度、不影响样本内容；
    - 失败也要计入（``ok=False``）：适配器抛出的异常会被转成
      ``error = "异常类型: 消息"``，不能把超时/崩溃的样本剔除——那会系统性高估；
    - 输出长表，一行一个样本，按 ``(adapter, task_id, repeat)`` 稳定排序，便于复现；
    - ``scorer(task_dict, output_dict)`` 可选，返回的分数写入 ``score`` 列。
    """

    if repeats < 1:
        raise ValueError("repeats 必须 >= 1")
    if concurrency < 1:
        raise ValueError("concurrency 必须 >= 1")

    semaphore = asyncio.Semaphore(concurrency)
    jobs = [
        _run_sample(adapter, task, repeat, seed, semaphore, scorer)
        for adapter in adapters
        for task in tasks
        for repeat in range(repeats)
    ]
    rows = list(await asyncio.gather(*jobs))
    rows.sort(key=lambda row: (str(row["adapter"]), str(row["task_id"]), int(row["repeat"])))
    return rows


def summarize(rows: Sequence[Mapping[str, Any]], *, by: str = "adapter") -> list[dict[str, Any]]:
    """把长表聚合成 8 个指标。

    ``by="adapter"`` 按适配器聚合；``by="adapter+task"`` 再细分到任务。
    ``success_rate`` 以样本的 ``ok`` 为准；打了分的结果仍保留 ``score`` 列，供报告另算阈值。
    """

    if by not in ("adapter", "adapter+task"):
        raise ValueError("by 只能是 'adapter' 或 'adapter+task'")

    groups: dict[tuple[str, ...], list[Mapping[str, Any]]] = {}
    for row in rows:
        if by == "adapter":
            key = (str(row.get("adapter", "")),)
        else:
            key = (str(row.get("adapter", "")), str(row.get("task_id", "")))
        groups.setdefault(key, []).append(row)

    summary: list[dict[str, Any]] = []
    for key in sorted(groups):
        group = groups[key]
        n = len(group)
        ok_count = sum(1 for row in group if bool(row.get("ok", False)))
        # 口径优先级：适配器显式报告的 recovery_success > "恢复过且最终成功"的推断。
        # 显式字段是唯一能区分"恢复失败但任务最终成功"的信息，不能被 ok 覆盖。
        measured = [row for row in group if row.get("recovery_success") is not None]
        if measured:
            recovery: float | None = (
                sum(1 for row in measured if bool(row["recovery_success"])) / len(measured)
            )
        else:
            resumed = [row for row in group if int(row.get("resume_count", 0)) > 0]
            recovery = (
                sum(1 for row in resumed if bool(row.get("ok", False))) / len(resumed)
                if resumed
                else None
            )
        record: dict[str, Any] = {"adapter": key[0]}
        if by == "adapter+task":
            record["task_id"] = key[1]
        record.update(
            {
                "n": n,
                "success_rate": ok_count / n,
                "avg_steps": sum(float(row.get("steps", 0)) for row in group) / n,
                "avg_tool_calls": sum(float(row.get("tool_calls", 0)) for row in group) / n,
                "avg_wall_clock_s": (
                    sum(float(row.get("wall_clock_s", 0.0)) for row in group) / n
                ),
                "total_cost_usd": sum(float(row.get("cost_usd", 0.0)) for row in group),
                "recovery_success": recovery,
                "duplicate_side_effects": sum(
                    int(row.get("duplicate_side_effects", 0)) for row in group
                ),
                "audit_completeness": (
                    sum(1 for row in group if bool(row.get("audit_complete", True))) / n
                ),
            }
        )
        summary.append(record)
    return summary


def to_markdown(matrix: Sequence[Mapping[str, Any]]) -> str:
    """把 :func:`summarize` 的输出渲染成中文表头的 markdown 表。"""

    headers = [
        "adapter",
        "任务数",
        "成功率",
        "步数",
        "工具调用",
        "耗时s",
        "成本USD",
        "恢复成功率",
        "重复副作用",
        "审计完整率",
    ]
    lines = [
        "| " + " | ".join(headers) + " |",
        "|" + "|".join(["---"] * len(headers)) + "|",
    ]
    for row in matrix:
        label = str(row.get("adapter", ""))
        if row.get("task_id"):
            label = f"{label}/{row['task_id']}"
        recovery = row.get("recovery_success")
        recovery_text = "—" if recovery is None else f"{float(recovery):.1%}"
        cells = [
            label,
            str(int(row.get("n", 0))),
            f"{float(row.get('success_rate', 0.0)):.1%}",
            f"{float(row.get('avg_steps', 0.0)):.1f}",
            f"{float(row.get('avg_tool_calls', 0.0)):.1f}",
            f"{float(row.get('avg_wall_clock_s', 0.0)):.2f}",
            f"{float(row.get('total_cost_usd', 0.0)):.4f}",
            recovery_text,
            str(int(row.get("duplicate_side_effects", 0))),
            f"{float(row.get('audit_completeness', 0.0)):.1%}",
        ]
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"

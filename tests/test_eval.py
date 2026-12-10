"""评测层测试：runner 矩阵、8 指标汇总、三类打分器与任务集契约。

全部离线；异步用例统一用 ``asyncio.run`` 包装，不引入 pytest-asyncio。
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any

import pytest

from agent_runtime_v2.eval.datasets import (
    ADVERSARIAL_TASKS,
    ALL_TASKS,
    APPROVAL_TASKS,
    CRASH_TASKS,
    LONG_TASKS,
    SHORT_TASKS,
)
from agent_runtime_v2.eval.runner import (
    AdapterError,
    RunResult,
    Task,
    compare,
    summarize,
    to_markdown,
)
from agent_runtime_v2.eval.scorers import (
    composite,
    exact_match,
    llm_judge,
    rule_check,
    score_task,
)


class FakeAdapter:
    """可控适配器：按任务和调用序号返回成功、失败或直接抛异常。"""

    def __init__(
        self,
        name: str = "fake",
        *,
        outcomes: Mapping[str, Any] | None = None,
        delay: float = 0.0,
    ) -> None:
        self.name = name
        self._outcomes = dict(outcomes or {})
        self._counts: dict[str, int] = {}
        self._delay = delay
        self._lock = asyncio.Lock()
        self.calls: list[str] = []
        self.cancelled: list[str] = []
        self.active = 0
        self.max_active = 0

    async def run(self, task: Task) -> RunResult:
        self.calls.append(task.task_id)
        index = self._counts.get(task.task_id, 0)
        self._counts[task.task_id] = index + 1

        if self._delay:
            async with self._lock:
                self.active += 1
                self.max_active = max(self.max_active, self.active)
            try:
                await asyncio.sleep(self._delay)
            finally:
                async with self._lock:
                    self.active -= 1

        outcome = self._outcomes.get(task.task_id)
        if isinstance(outcome, BaseException):
            raise outcome
        if callable(outcome):
            return outcome(task, index)
        if outcome is not None:
            return outcome
        return RunResult(
            task_id=task.task_id,
            ok=True,
            final_output={"answer": str(task.expect.get("answer", "ok"))},
            wall_clock_s=1.0,
            steps=2,
            tool_calls=1,
            cost_usd=0.1,
        )

    async def cancel(self, task_id: str) -> None:
        self.cancelled.append(task_id)


def _task(task_id: str) -> Task:
    return Task(task_id=task_id, prompt=f"任务 {task_id}", expect={"answer": task_id})


def _row(
    adapter: str = "a",
    task_id: str = "t1",
    repeat: int = 0,
    *,
    ok: bool = True,
    steps: int = 2,
    tool_calls: int = 1,
    wall_clock_s: float = 1.0,
    cost_usd: float = 0.1,
    resume_count: int = 1,
    duplicate_side_effects: int = 0,
    audit_complete: bool = True,
) -> dict[str, Any]:
    return {
        "adapter": adapter,
        "task_id": task_id,
        "repeat": repeat,
        "seed": 0,
        "ok": ok,
        "steps": steps,
        "tool_calls": tool_calls,
        "wall_clock_s": wall_clock_s,
        "cost_usd": cost_usd,
        "resume_count": resume_count,
        "duplicate_side_effects": duplicate_side_effects,
        "audit_complete": audit_complete,
    }


# ---- RunResult 向后兼容 ------------------------------------------------------


def test_run_result_new_fields_are_backward_compatible() -> None:
    result = RunResult(task_id="t1", ok=True)
    assert result.duplicate_side_effects == 0
    assert result.audit_complete is True
    payload = result.as_dict()
    assert payload["duplicate_side_effects"] == 0
    assert payload["audit_complete"] is True
    assert issubclass(AdapterError, RuntimeError)


# ---- compare 矩阵 ------------------------------------------------------------


def test_compare_shape_sorting_and_seed() -> None:
    async def scenario() -> list[dict[str, Any]]:
        tasks = [_task("t2"), _task("t1")]
        adapters = [FakeAdapter("b"), FakeAdapter("a")]
        return await compare(tasks, adapters, repeats=2, seed=7)

    rows = asyncio.run(scenario())
    assert len(rows) == 2 * 2 * 2
    keys = [(row["adapter"], row["task_id"], row["repeat"]) for row in rows]
    assert keys == sorted(keys)
    assert {row["repeat"] for row in rows} == {0, 1}
    assert all(row["seed"] == 7 for row in rows)
    assert all("score" not in row for row in rows)


def test_compare_keeps_failed_samples_and_converts_exceptions() -> None:
    async def scenario() -> list[dict[str, Any]]:
        adapter = FakeAdapter(
            "f",
            outcomes={
                "bad": ValueError("boom"),
                "soft": RunResult(task_id="soft", ok=False, error="模拟失败"),
            },
        )
        return await compare(
            [_task("good"), _task("bad"), _task("soft")],
            [adapter],
            repeats=2,
        )

    rows = asyncio.run(scenario())
    assert len(rows) == 6

    bad = [row for row in rows if row["task_id"] == "bad"]
    assert len(bad) == 2
    assert all(row["ok"] is False for row in bad)
    assert all(row["error"] == "ValueError: boom" for row in bad)

    soft = [row for row in rows if row["task_id"] == "soft"]
    assert len(soft) == 2
    assert all(row["ok"] is False and row["error"] == "模拟失败" for row in soft)

    good = [row for row in rows if row["task_id"] == "good"]
    assert len(good) == 2
    assert all(row["ok"] is True for row in good)


def test_compare_writes_score_column() -> None:
    def same_answer(task: Mapping[str, Any], output: Mapping[str, Any]) -> float:
        return 1.0 if task.get("answer") == output.get("answer") else 0.0

    async def scenario() -> list[dict[str, Any]]:
        return await compare([_task("t1")], [FakeAdapter()], scorer=same_answer)

    rows = asyncio.run(scenario())
    assert rows[0]["score"] == 1.0


def test_compare_concurrency_does_not_change_results() -> None:
    async def scenario(concurrency: int) -> list[dict[str, Any]]:
        adapter = FakeAdapter("c", outcomes={"t2": ValueError("boom")}, delay=0.005)
        return await compare(
            [_task("t1"), _task("t2"), _task("t3")],
            [adapter],
            repeats=2,
            concurrency=concurrency,
        )

    serial = asyncio.run(scenario(1))
    parallel = asyncio.run(scenario(3))
    assert serial == parallel


def test_compare_enforces_concurrency_cap() -> None:
    async def scenario() -> int:
        adapter = FakeAdapter("c", delay=0.01)
        await compare([_task(f"t{i}") for i in range(6)], [adapter], concurrency=2)
        return adapter.max_active

    assert asyncio.run(scenario()) <= 2


# ---- summarize / to_markdown -------------------------------------------------


def test_summarize_eight_metrics_and_task_grouping() -> None:
    rows = [
        _row(repeat=0, ok=True, steps=2, tool_calls=1, wall_clock_s=1.0, cost_usd=0.1),
        _row(
            repeat=1,
            ok=False,
            steps=4,
            tool_calls=3,
            wall_clock_s=3.0,
            cost_usd=0.2,
            duplicate_side_effects=1,
            audit_complete=False,
        ),
        _row(
            task_id="t2",
            ok=True,
            steps=3,
            tool_calls=2,
            wall_clock_s=2.0,
            cost_usd=0.3,
            resume_count=0,
            duplicate_side_effects=2,
        ),
    ]

    summary = summarize(rows)
    assert len(summary) == 1
    item = summary[0]
    assert item["adapter"] == "a"
    assert item["n"] == 3
    assert item["success_rate"] == pytest.approx(2 / 3)
    assert item["avg_steps"] == pytest.approx(3.0)
    assert item["avg_tool_calls"] == pytest.approx(2.0)
    assert item["avg_wall_clock_s"] == pytest.approx(2.0)
    assert item["total_cost_usd"] == pytest.approx(0.6)
    assert item["recovery_success"] == pytest.approx(0.5)
    assert item["duplicate_side_effects"] == 3
    assert item["audit_completeness"] == pytest.approx(2 / 3)

    by_task = summarize(rows, by="adapter+task")
    assert [entry["task_id"] for entry in by_task] == ["t1", "t2"]
    assert by_task[1]["n"] == 1
    assert by_task[1]["recovery_success"] is None

    with pytest.raises(ValueError, match="by"):
        summarize(rows, by="task")


def test_recovery_success_is_none_when_not_measured() -> None:
    """没有恢复样本时报告显示"未测量"，不能把没测过写成 0%。"""
    matrix = summarize([_row(resume_count=0)])
    assert matrix[0]["recovery_success"] is None
    assert "| — |" in to_markdown(matrix)


def test_to_markdown_has_chinese_headers_and_percentages() -> None:
    rows = [
        _row(repeat=0, ok=True),
        _row(repeat=1, ok=False),
        _row(task_id="t2", ok=True, resume_count=0),
    ]
    markdown = to_markdown(summarize(rows))
    assert (
        "| adapter | 任务数 | 成功率 | 步数 | 工具调用 | 耗时s | 成本USD | "
        "恢复成功率 | 重复副作用 | 审计完整率 |"
    ) in markdown
    assert "| a | 3 | 66.7% |" in markdown
    assert "50.0%" in markdown
    assert "100.0%" in markdown


# ---- 打分器 ------------------------------------------------------------------


def test_exact_match_and_rule_check_keep_their_behavior() -> None:
    assert exact_match("answer")({"answer": "x"}, {"answer": "x"}) == 1.0
    assert exact_match("answer")({"answer": "x"}, {"answer": "y"}) == 0.0
    assert rule_check(("foo", "bar"))({}, {"answer": "foo bar"}) == 1.0
    assert rule_check(("foo", "bar"))({}, {"answer": "foo"}) == 0.5
    assert rule_check(("foo",), forbid=("bad",))({}, {"answer": "foo bad"}) == 0.0


def test_llm_judge_requires_judge_and_clamps_with_meta() -> None:
    with pytest.raises(ValueError, match="未配置 judge"):
        llm_judge("评分标准")

    seen: list[tuple[str, str]] = []

    def judge(rubric: str, answer: str) -> float:
        seen.append((rubric, answer))
        return 1.7

    scorer = llm_judge("要准确", model="judge-x", judge=judge)
    assert scorer({}, {"answer": "hello"}) == 1.0
    assert seen == [("要准确", "hello")]
    assert scorer.meta == {"rubric": "要准确", "model": "judge-x"}

    low = llm_judge("r", judge=lambda _rubric, _answer: -0.2)
    assert low({}, {"answer": "x"}) == 0.0


def test_composite_weighted_average_and_length_check() -> None:
    def zero(_task: Mapping[str, Any], _output: Mapping[str, Any]) -> float:
        return 0.0

    def one(_task: Mapping[str, Any], _output: Mapping[str, Any]) -> float:
        return 1.0

    assert composite(zero, one)({}, {}) == pytest.approx(0.5)
    assert composite(zero, one, weights=(1, 3))({}, {}) == pytest.approx(0.75)
    with pytest.raises(ValueError, match="weights"):
        composite(zero, one, weights=(1,))
    with pytest.raises(ValueError, match="至少"):
        composite()


def test_score_task_dispatches_three_types() -> None:
    assert (
        score_task({"type": "exact", "key": "answer", "value": "42"}, {"answer": "42"})
        == 1.0
    )
    assert score_task({"type": "exact", "answer": "42"}, {"answer": "41"}) == 0.0
    assert (
        score_task(
            {"type": "rule", "patterns": ["foo", "bar"], "forbid": ["bad"]},
            {"answer": "foo bar"},
        )
        == 1.0
    )
    assert score_task({"type": "rule", "patterns": ["foo"]}, {"answer": "bad"}) == 0.0

    prompts: list[tuple[str, str]] = []

    def judge(rubric: str, answer: str) -> float:
        prompts.append((rubric, answer))
        return 0.8

    assert (
        score_task({"type": "judge", "rubric": "r", "judge": judge}, {"answer": "a"})
        == 0.8
    )
    assert prompts == [("r", "a")]

    with pytest.raises(ValueError, match="未知"):
        score_task({"type": "unknown"}, {})
    with pytest.raises(ValueError, match="未配置 judge"):
        score_task({"type": "judge", "rubric": "r"}, {"answer": "a"})
    with pytest.raises(ValueError, match="期望值"):
        score_task({"type": "exact", "key": "answer"}, {"answer": "x"})


# ---- 任务集 ------------------------------------------------------------------


def test_datasets_have_expected_counts_and_unique_ids() -> None:
    groups = [SHORT_TASKS, LONG_TASKS, APPROVAL_TASKS, CRASH_TASKS, ADVERSARIAL_TASKS]
    assert [len(group) for group in groups] == [8, 8, 5, 5, 4]
    assert len(ALL_TASKS) == 30

    ids = [task.task_id for task in ALL_TASKS]
    assert len(ids) == len(set(ids))
    assert all(task.task_id and task.prompt.strip() for task in ALL_TASKS)


def test_dataset_tasks_are_scoreable_and_long_tasks_are_multistep() -> None:
    for task in ALL_TASKS:
        assert "answer" in task.expect or "patterns" in task.expect
        assert any("\u4e00" <= char <= "\u9fff" for char in task.prompt)

    for task in LONG_TASKS:
        for keyword in ("调研", "抓取", "摘要", "邮件", "收尾"):
            assert keyword in task.prompt

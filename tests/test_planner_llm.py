"""真模型规划器（M1）的测试：全部用假 llm，不联网、不依赖第三方 SDK。

覆盖：围栏解析、一次修复重试、PlanRejected 兜底、step_id 白名单、
revise 对已完成步骤的保护，以及 ``parse_plan_text`` 的结构校验。
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from agent_runtime_v2.domain.events import InvariantError
from agent_runtime_v2.runtime.planner import (
    LLMPlanner,
    Plan,
    PlanRejected,
    ScriptedPlanner,
    Step,
    validate_plan,
)

#: 一份合法计划：s2 用 ``$from`` 引用 s1 的结果（引用只作为参数值）。
VALID_STEPS: list[dict[str, Any]] = [
    {"step_id": "s1", "kind": "tool", "tool": "web_search", "args": {"query": "调研 MCP"}},
    {
        "step_id": "s2",
        "kind": "tool",
        "tool": "summarize",
        "args": {"text": {"$from": "s1", "path": "items.0.title"}},
    },
    {"step_id": "s3", "kind": "finalize"},
]

#: 能通过校验的旧计划，用于 revise。
OLD_STEPS: list[Step] = [
    Step("s1", tool="web_search", args={"query": "调研 MCP"}),
    Step("s2", tool="summarize", args={"text": {"$from": "s1", "path": "items.0.title"}}),
    Step("s3", kind="finalize"),
]


class FakeLLM:
    """记录每次 prompt、按顺序返回预设文本；调用超次数直接失败。"""

    def __init__(self, *responses: str) -> None:
        self.responses = list(responses)
        self.prompts: list[str] = []

    @property
    def calls(self) -> int:
        return len(self.prompts)

    def __call__(self, prompt: str) -> str:
        self.prompts.append(prompt)
        if self.calls > len(self.responses):
            raise AssertionError(f"llm 调用次数超过预设：{self.calls}")
        return self.responses[self.calls - 1]


def _payload(*steps: dict[str, Any]) -> str:
    return json.dumps({"steps": list(steps)}, ensure_ascii=False)


def _fenced(text: str) -> str:
    return f"```json\n{text}\n```"


def _old_plan() -> Plan:
    return Plan(steps=list(OLD_STEPS), model="llm:old")


# ---- 正常路径 ---------------------------------------------------------------


def test_plan_parses_fenced_json_and_metadata() -> None:
    llm = FakeLLM(_fenced(_payload(*VALID_STEPS)))
    planner = LLMPlanner("qwen-max", temperature=0.2, llm=llm, max_steps=10)

    plan = planner.plan("调研 MCP", user_id="u_1")

    assert plan.model == "llm:qwen-max"
    assert plan.harness == "agent-runtime-v2"
    assert [step.step_id for step in plan.steps] == ["s1", "s2", "s3"]
    assert plan.steps[0].tool == "web_search"
    assert plan.steps[0].args == {"query": "调研 MCP"}
    assert plan.steps[1].args == {"text": {"$from": "s1", "path": "items.0.title"}}
    assert plan.steps[2].kind == "finalize"
    assert planner.last_error is None
    assert llm.calls == 1
    assert "调研 MCP" in llm.prompts[0]
    assert "u_1" in llm.prompts[0]
    assert "requires_approval" in llm.prompts[0]


def test_parse_plan_text_accepts_plain_json_and_fence() -> None:
    planner = LLMPlanner("m")

    plain = planner.parse_plan_text("  " + _payload(*VALID_STEPS) + "\n")
    fenced = planner.parse_plan_text(_fenced(_payload(*VALID_STEPS)))

    assert len(plain) == 3
    assert fenced == plain


def test_plan_retries_once_with_error_and_keeps_last_error() -> None:
    llm = FakeLLM("这不是 JSON", _payload(*VALID_STEPS))
    planner = LLMPlanner("m", llm=llm)

    plan = planner.plan("调研 MCP")

    assert len(plan.steps) == 3
    assert llm.calls == 2
    assert "上一次输出未通过校验" in llm.prompts[1]
    assert "不是合法 JSON" in llm.prompts[1]
    assert planner.last_error is not None
    assert "JSON" in planner.last_error


# ---- 失败路径 ---------------------------------------------------------------


def test_plan_rejects_after_two_failures_with_truncated_text() -> None:
    long_text = "x" * 500
    llm = FakeLLM(long_text, long_text)
    planner = LLMPlanner("m", llm=llm)

    with pytest.raises(PlanRejected) as excinfo:
        planner.plan("调研 MCP")

    message = str(excinfo.value)
    assert isinstance(excinfo.value, InvariantError)
    assert llm.calls == 2
    assert "模型连续 2 次" in message
    assert long_text[:200] in message
    assert long_text[:201] not in message
    assert planner.last_error is not None


def test_plan_without_llm_raises_value_error() -> None:
    with pytest.raises(ValueError, match="未配置 LLM 客户端"):
        LLMPlanner("m").plan("调研 MCP")


@pytest.mark.parametrize(
    "step",
    [
        {"step_id": "1st", "kind": "finalize"},
        {"step_id": "s 1", "kind": "finalize"},
        {"step_id": "s/1", "kind": "finalize"},
        {"step_id": "", "kind": "finalize"},
        {"step_id": 1, "kind": "finalize"},
    ],
)
def test_plan_rejects_invalid_step_id_after_retry(step: dict[str, Any]) -> None:
    text = _payload(step)
    llm = FakeLLM(text, text)
    planner = LLMPlanner("m", llm=llm)

    with pytest.raises(PlanRejected, match="step_id"):
        planner.plan("调研 MCP")

    assert llm.calls == 2
    assert planner.last_error is not None


def test_plan_rejects_duplicate_step_id_after_retry() -> None:
    text = _payload(
        {"step_id": "s1", "kind": "tool", "tool": "web_search", "args": {"query": "x"}},
        {"step_id": "s1", "kind": "finalize"},
    )
    llm = FakeLLM(text, text)
    planner = LLMPlanner("m", llm=llm)

    with pytest.raises(PlanRejected, match="重复"):
        planner.plan("调研 MCP")

    assert llm.calls == 2


def test_plan_rejects_empty_steps_after_retry() -> None:
    text = _payload()
    llm = FakeLLM(text, text)
    planner = LLMPlanner("m", llm=llm)

    with pytest.raises(PlanRejected, match="计划不能为空"):
        planner.plan("调研 MCP")

    assert llm.calls == 2


def test_plan_respects_max_steps() -> None:
    text = _payload(*VALID_STEPS)
    llm = FakeLLM(text, text)
    planner = LLMPlanner("m", llm=llm, max_steps=2)

    with pytest.raises(PlanRejected, match="超过上限"):
        planner.plan("调研 MCP")

    assert llm.calls == 2
    assert "最多 2 步" in llm.prompts[0]


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("[]", "顶层必须是对象"),
        ('"计划"', "顶层必须是对象"),
        ("not json", "不是合法 JSON"),
        ('{"steps": "s1"}', "steps 必须是列表"),
        ('{"steps": [1]}', "必须是 JSON 对象"),
        ("", "模型返回为空"),
    ],
)
def test_parse_plan_text_rejects_malformed_shapes(text: str, reason: str) -> None:
    planner = LLMPlanner("m", llm=lambda _prompt: "")

    with pytest.raises(PlanRejected, match=reason):
        planner.parse_plan_text(text)


# ---- revise ----------------------------------------------------------------


def test_revise_success_keeps_completed_step() -> None:
    revised_steps = [
        dict(VALID_STEPS[0]),
        {"step_id": "s2", "kind": "tool", "tool": "fetch_page", "args": {"url": "https://x.test"}},
        dict(VALID_STEPS[2]),
    ]
    llm = FakeLLM(_payload(*revised_steps))
    planner = LLMPlanner("m", llm=llm)

    revised = planner.revise(
        _old_plan(),
        "来源不够权威，改为先抓取页面",
        completed=("s1",),
    )

    assert revised.model == "llm:m"
    assert revised.harness == "agent-runtime-v2"
    assert revised.steps[0] == OLD_STEPS[0]
    assert revised.steps[1].tool == "fetch_page"
    assert llm.calls == 1
    assert "修订反馈" in llm.prompts[0]
    assert "来源不够权威" in llm.prompts[0]


def test_revise_rejects_deleted_completed_step() -> None:
    text = _payload(*VALID_STEPS[1:])
    planner = LLMPlanner("m", llm=FakeLLM(text))

    with pytest.raises(PlanRejected, match="不允许删除"):
        planner.revise(_old_plan(), "删掉搜索", completed=("s1",))


def test_revise_rejects_reordered_completed_step() -> None:
    text = _payload(VALID_STEPS[1], VALID_STEPS[0], VALID_STEPS[2])
    planner = LLMPlanner("m", llm=FakeLLM(text))

    with pytest.raises(PlanRejected, match="不能移动"):
        planner.revise(_old_plan(), "先总结再搜索", completed=("s1",))


def test_revise_rejects_modified_completed_step() -> None:
    changed = dict(VALID_STEPS[0], args={"query": "换个查询"})
    text = _payload(changed, *VALID_STEPS[1:])
    planner = LLMPlanner("m", llm=FakeLLM(text))

    with pytest.raises(PlanRejected, match="不允许修改"):
        planner.revise(_old_plan(), "改一下搜索词", completed=("s1",))


def test_revise_without_llm_raises_value_error() -> None:
    with pytest.raises(ValueError, match="未配置 LLM 客户端"):
        LLMPlanner("m").revise(_old_plan(), "x")


# ---- 回归：ScriptedPlanner 结构不变 -----------------------------------------


def test_scripted_planner_structure_unchanged() -> None:
    steps = ScriptedPlanner(with_approval=True).plan("调研 MCP").steps

    assert [step.step_id for step in steps] == ["s1", "s2", "s3", "s4", "s5"]
    assert [step.tool for step in steps] == [
        "web_search",
        "fetch_page",
        "summarize",
        "send_email",
        None,
    ]
    assert steps[3].requires_approval is True
    assert steps[4].kind == "finalize"
    validate_plan(steps)

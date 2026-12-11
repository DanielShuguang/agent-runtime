"""契约测试：守护骨架的**不变量**，而不是业务功能。

这些测试不需要 Restate、不需要网络、不需要模型。它们保证：
- 事件链与折叠是确定的（评测可复现的前提）；
- I1/I4/I5/I6/I7/I8 在代码里真的会拦人（不是文档里写写）；
- 计划校验能挡住 v1 踩过的坑。
"""

from __future__ import annotations

import dataclasses

import pytest

from agent_runtime_v2.audit.ledger import InMemoryLedger
from agent_runtime_v2.domain.events import EventType, InvariantError
from agent_runtime_v2.domain.state import STEP_PENDING, STEP_RUNNING, fold
from agent_runtime_v2.runtime.planner import ScriptedPlanner, Step, validate_plan
from agent_runtime_v2.tools.gateway import call_key

RUN = "run_test"


def _created(ledger: InMemoryLedger) -> None:
    ledger.append(RUN, EventType.RUN_CREATED, {"task": "调研 MCP", "org_id": "org_1", "user_id": "u_1"})


def _planned(ledger: InMemoryLedger, *, approval: bool = False) -> list[dict]:
    steps = ScriptedPlanner(with_approval=approval).plan("调研 MCP").as_dict()["steps"]
    ledger.append(RUN, EventType.PLAN_READY, {"plan": steps})
    return steps


# ---- 账本 -------------------------------------------------------------------


def test_chain_verifies_and_detects_tampering() -> None:
    ledger = InMemoryLedger()
    _created(ledger)
    ledger.append(RUN, EventType.RUN_CLAIMED, {"fence": 1, "owner": "w-a"})
    ledger.verify_chain(RUN)

    events = ledger.read(RUN)
    tampered = dataclasses.replace(events[1], payload={"fence": 99, "owner": "attacker"})
    ledger._events[RUN][1] = tampered  # 直接改，模拟存储被篡改
    with pytest.raises(InvariantError):
        ledger.verify_chain(RUN)


def test_seq_must_be_contiguous() -> None:
    ledger = InMemoryLedger()
    _created(ledger)
    _planned(ledger)
    events = ledger.read(RUN)
    # 制造断号：把第 2 条的 seq 改成 5
    ledger._events[RUN][1] = dataclasses.replace(events[1], seq=5)
    with pytest.raises(InvariantError, match="seq 不连续"):
        ledger.verify_chain(RUN)


# ---- 折叠与不变量 ------------------------------------------------------------


def test_fold_tracks_lifecycle_and_orphan_intents() -> None:
    ledger = InMemoryLedger()
    _created(ledger)
    ledger.append(RUN, EventType.RUN_CLAIMED, {"fence": 1, "owner": "w-a"})
    _planned(ledger)
    key = call_key(RUN, "s1", "web_search", {"query": "调研 MCP"})
    ledger.append(RUN, EventType.STEP_STARTED, {"step_id": "s1"})
    ledger.append(RUN, EventType.TOOL_INTENT, {"step_id": "s1", "call_key": key, "tool": "web_search"})

    state = ledger.state(RUN)
    assert state.status == "running"
    assert state.steps["s1"].status == STEP_RUNNING
    assert state.steps["s2"].status == STEP_PENDING
    # 有意图无结果 → 恢复时必须先对账
    assert state.orphan_intents == [key]
    assert state.next_step() is not None and state.next_step().step_id == "s2"


def test_tool_result_without_intent_is_rejected() -> None:
    """I4：先有意图，再有结果。"""
    ledger = InMemoryLedger()
    _created(ledger)
    _planned(ledger)
    with pytest.raises(InvariantError, match="I4"):
        ledger.append(RUN, EventType.TOOL_RESULT, {"step_id": "s1", "call_key": "call_x", "result": {}})
    assert len(ledger.read(RUN)) == 2


def test_duplicate_result_is_rejected() -> None:
    """I5：同一 call_key 不得有两条结果。"""
    ledger = InMemoryLedger()
    _created(ledger)
    _planned(ledger)
    key = "call_dup"
    ledger.append(RUN, EventType.TOOL_INTENT, {"step_id": "s1", "call_key": key, "tool": "web_search"})
    ledger.append(RUN, EventType.TOOL_RESULT, {"step_id": "s1", "call_key": key, "result": {}})
    with pytest.raises(InvariantError, match="I5"):
        ledger.append(RUN, EventType.TOOL_RESULT, {"step_id": "s1", "call_key": key, "result": {}})
    assert len(ledger.read(RUN)) == 4
    assert ledger.state(RUN).results[key]["result"] == {}


def test_approval_resolved_requires_request() -> None:
    """I7：放行必须对应一个未决的申请。"""
    ledger = InMemoryLedger()
    _created(ledger)
    _planned(ledger, approval=True)
    with pytest.raises(InvariantError, match="I7"):
        ledger.append(RUN, EventType.APPROVAL_RESOLVED, {"step_id": "s4", "decision": "approved", "by": "alice"})
    assert len(ledger.read(RUN)) == 2


def test_approval_happy_path_changes_step_status() -> None:
    ledger = InMemoryLedger()
    _created(ledger)
    _planned(ledger, approval=True)
    ledger.append(RUN, EventType.APPROVAL_REQUESTED, {"step_id": "s4", "action": "send_email"})
    assert ledger.state(RUN).status == "waiting_approval"
    assert ledger.state(RUN).pending_approval == "s4"
    ledger.append(RUN, EventType.APPROVAL_RESOLVED, {"step_id": "s4", "decision": "approved", "by": "alice"})
    state = ledger.state(RUN)
    assert state.pending_approval is None
    assert state.steps["s4"].status == STEP_PENDING


def test_terminal_state_rejects_more_events() -> None:
    """I6：终态之后不得再有业务事件。

    R1 起在 ``append`` 入口就拦截（而不是先写一条脏事件、到折叠时才报错）：
    账本是审计证据，不该留下"确定非法"的记录。
    """
    ledger = InMemoryLedger()
    _created(ledger)
    ledger.append(RUN, EventType.RUN_COMPLETED, {"steps_total": 0})
    with pytest.raises(InvariantError, match="I6"):
        ledger.append(RUN, EventType.STEP_STARTED, {"step_id": "s1"})
    assert len(ledger.read(RUN)) == 2
    assert ledger.state(RUN).status == "completed"


def test_fence_must_increase() -> None:
    """I8：被顶替的 worker 不能回来覆盖。"""
    ledger = InMemoryLedger()
    _created(ledger)
    ledger.append(RUN, EventType.RUN_CLAIMED, {"fence": 2, "owner": "w-b"})
    with pytest.raises(InvariantError, match="I8"):
        ledger.append(RUN, EventType.RUN_CLAIMED, {"fence": 1, "owner": "w-a"})
    assert len(ledger.read(RUN)) == 2
    assert ledger.state(RUN).fence == 2


# ---- 计划与幂等键 ------------------------------------------------------------


def test_plan_rejects_from_as_whole_args() -> None:
    """v1 的踩坑：``$from`` 只能作为参数值，不能整体替换 args。"""
    bad = [Step("s1", tool="fetch_page", args={"$from": "s0", "path": "a.b"})]
    with pytest.raises(InvariantError, match=r"\$from"):
        validate_plan(bad)


def test_plan_rejects_duplicate_and_empty() -> None:
    with pytest.raises(InvariantError, match="重复"):
        validate_plan([Step("s1", tool="web_search"), Step("s1", tool="web_search")])
    with pytest.raises(InvariantError, match="不能为空"):
        validate_plan([])


def test_scripted_planner_is_deterministic() -> None:
    a = ScriptedPlanner().plan("调研 MCP").as_dict()
    b = ScriptedPlanner().plan("调研 MCP").as_dict()
    assert a == b
    assert [s["step_id"] for s in a["steps"]] == ["s1", "s2", "s3", "s4", "s5"]


def test_call_key_is_pure_and_sensitive_to_args() -> None:
    k1 = call_key("run_1", "s1", "web_search", {"query": "x"})
    k2 = call_key("run_1", "s1", "web_search", {"query": "x"})
    k3 = call_key("run_1", "s1", "web_search", {"query": "y"})
    assert k1 == k2 != k3
    assert k1.startswith("call_") and len(k1) == len("call_") + 24


def test_fold_of_empty_stream() -> None:
    state = fold([])
    assert state.status == "queued" and state.run_id == ""

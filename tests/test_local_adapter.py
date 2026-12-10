"""``LocalHarnessAdapter`` 单元测试：全部离线，不联网、不发真实邮件。"""

from __future__ import annotations

import asyncio

from agent_runtime_v2.eval.local_adapter import LocalHarnessAdapter, offline_tool_specs
from agent_runtime_v2.eval.runner import Task
from agent_runtime_v2.runtime.planner import ScriptedPlanner
from agent_runtime_v2.tools.gateway import ToolSpec


def make_adapter(tmp_path, *, planner=None, tools=None) -> LocalHarnessAdapter:
    return LocalHarnessAdapter(
        planner=planner or ScriptedPlanner(),
        tools=tools if tools is not None else offline_tool_specs(tmp_path / "outbox"),
    )


def test_short_task_ok_and_audit_complete(tmp_path):
    adapter = make_adapter(tmp_path)
    result = asyncio.run(adapter.run(Task("t_ok", "查资料并总结")))

    assert result.task_id == "t_ok"
    assert result.ok is True
    assert result.steps == 5
    assert result.tool_calls == 4
    assert result.audit_complete is True
    assert result.duplicate_side_effects == 0
    assert result.cost_usd == 0.0
    assert result.error == ""
    assert result.final_output["status"] == "completed"
    assert result.recovery_success is None
    # send_email 只落了一次临时 outbox，且没有真的联网
    assert len(list((tmp_path / "outbox").glob("*.json"))) == 1


def test_planner_failure_maps_to_failed_status(tmp_path):
    class BoomPlanner:
        def plan(self, task):
            raise RuntimeError("计划器爆炸")

    adapter = make_adapter(tmp_path, planner=BoomPlanner())
    result = asyncio.run(adapter.run(Task("t_bad", "随便")))

    assert result.ok is False
    assert result.final_output["status"] == "failed"
    assert result.steps == 0
    # 计划失败仍被账本记录，审计链是完整的；错误信息在 run.failed 里（adapter 不再抛）
    assert result.audit_complete is True
    assert result.recovery_success is None


def test_adapter_exception_returns_error(tmp_path, monkeypatch):
    from agent_runtime_v2.eval import local_adapter

    def boom(url: str):
        raise RuntimeError("磁盘满了")

    monkeypatch.setattr(local_adapter, "Database", boom)
    result = asyncio.run(make_adapter(tmp_path).run(Task("t_db", "查资料")))

    assert result.ok is False
    assert "磁盘满了" in result.error
    assert result.audit_complete is False
    assert result.recovery_success is None


def test_tool_failure_maps_to_failed_status(tmp_path):
    async def explode(query: str):
        raise RuntimeError("搜索接口挂了")

    broken = dict(offline_tool_specs(tmp_path / "outbox"))
    broken["web_search"] = ToolSpec("web_search", required=("query",), fn=explode)
    adapter = LocalHarnessAdapter(tools=broken)
    result = asyncio.run(adapter.run(Task("t_tool", "查资料")))

    assert result.ok is False
    assert result.final_output["status"] == "failed"
    # 失败步骤发生在 s1，但计划仍记录 5 步、审计链仍完整
    assert result.steps == 5
    assert result.audit_complete is True


def test_auto_approve_runs_through_approval_gate(tmp_path):
    """对比矩阵里的审批变体：自动批准后仍完成，并记一次审批跳数。"""
    adapter = LocalHarnessAdapter(
        planner=ScriptedPlanner(with_approval=True),
        tools=offline_tool_specs(tmp_path / "outbox"),
        name="local-approval",
        auto_approve=True,
    )
    assert adapter.name == "local-approval"
    result = asyncio.run(adapter.run(Task("t_approve", "查资料并总结")))

    assert result.ok is True
    assert result.final_output["status"] == "completed"
    assert result.tool_calls == 4
    assert result.approval_hops == 1
    assert result.duplicate_side_effects == 0
    assert result.audit_complete is True


def test_cancel_is_noop(tmp_path):
    adapter = make_adapter(tmp_path)

    async def go():
        await adapter.cancel("run_not_there")
        return True

    assert asyncio.run(go()) is True


def test_offline_tool_specs_are_offline(tmp_path):
    tools = offline_tool_specs(tmp_path / "outbox")
    assert set(tools) == {"web_search", "fetch_page", "summarize", "send_email"}

    searched = asyncio.run(tools["web_search"].fn("MCP 协议"))
    assert searched["items"]
    assert all(item["url"].startswith("https://offline.invalid/") for item in searched["items"])
    page = asyncio.run(tools["fetch_page"].fn("https://offline.invalid/1"))
    assert page["text"]

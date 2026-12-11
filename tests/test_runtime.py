"""端到端运行时测试：提交、执行、审批、崩溃恢复、幂等。

这些测试覆盖 docs/04 的 S2（持久执行 + 审批）与 S3（崩溃恢复），
全部离线、全部用本地 durable 内核（不依赖 Restate）。
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from agent_runtime.audit.db import Database
from agent_runtime.audit.durable import WorkerCrash
from agent_runtime.audit.ledger import SqliteLedger
from agent_runtime.audit.side_effects import SideEffectStore
from agent_runtime.domain.events import EventType
from agent_runtime.domain.state import (
    STATUS_CANCELLED,
    STATUS_COMPLETED,
    STATUS_WAITING_APPROVAL,
)
from agent_runtime.memory.store import Fact, SqliteMemoryStore
from agent_runtime.runtime.local import LocalRuntime, RuntimeOptions
from agent_runtime.runtime.planner import ScriptedPlanner
from agent_runtime.runtime.skills import Skill, SkillLibrary
from agent_runtime.tools.gateway import Gateway, ToolSpec
from agent_runtime.tools.permissions import Role, User, UserRegistry


class Calls:
    """记录每个工具被真实调用的次数——幂等测试的核心证据。"""

    def __init__(self) -> None:
        self.counts: dict[str, int] = {}

    def hit(self, name: str) -> None:
        self.counts[name] = self.counts.get(name, 0) + 1


def make_gateway(calls: Calls, allowed: set[str] | None = None) -> Gateway:
    async def web_search(query: str) -> dict[str, Any]:
        calls.hit("web_search")
        return {"query": query, "items": [{"title": "T", "url": "https://example.com/a"}]}

    async def fetch_page(url: str) -> dict[str, Any]:
        calls.hit("fetch_page")
        return {"url": url, "title": "T", "text": "这是正文。它有两句话。"}

    async def summarize(text: str) -> dict[str, Any]:
        calls.hit("summarize")
        return {"summary": "摘要", "truncated": True}

    async def send_email(to: str, body: str, subject: str = "S") -> dict[str, Any]:
        calls.hit("send_email")
        return {"external_id": "mail_fixed", "deduped": False, "mode": "outbox", "to": to}

    specs = {
        "web_search": ToolSpec("web_search", required=("query",), fn=web_search),
        "fetch_page": ToolSpec("fetch_page", required=("url",), fn=fetch_page),
        "summarize": ToolSpec("summarize", required=("text",), fn=summarize),
        "send_email": ToolSpec(
            "send_email", required=("to", "body"), side_effect=True, fn=send_email
        ),
    }
    return Gateway(
        specs,
        allowed=frozenset(allowed if allowed is not None else specs),
        side_effects=None,
        timeout_s=2.0,
    )


def make_runtime(
    tmp_path: Path,
    calls: Calls,
    *,
    approval: bool = False,
    registry: UserRegistry | None = None,
    gateway: Gateway | None = None,
    approval_timeout_s: float = 3600,
    planner: Any = None,
    memory: bool = False,
    skills: Any = None,
) -> LocalRuntime:
    db = Database(f"sqlite:///{tmp_path / 'runtime.db'}")
    ledger = SqliteLedger(db)
    gw = gateway or make_gateway(calls)
    if gw.side_effects is None:
        gw.side_effects = SideEffectStore(db)
    return LocalRuntime(
        db,
        ledger=ledger,
        planner=planner or ScriptedPlanner(with_approval=approval),
        gateway=gw,
        registry=registry,
        options=RuntimeOptions(approval_timeout_s=approval_timeout_s, tool_timeout_s=2.0),
        memory=SqliteMemoryStore(db) if memory else None,
        skills=skills,
    )


def event_types(runtime: LocalRuntime, run_id: str) -> list[str]:
    return [event.type for event in runtime.events(run_id)]


def test_run_completes_and_is_idempotent(tmp_path: Path) -> None:
    calls = Calls()
    runtime = make_runtime(tmp_path, calls)
    summary = asyncio.run(runtime.run("查资料并总结", user_id="u1", org_id="org1"))
    assert summary["status"] == STATUS_COMPLETED
    assert set(summary["steps"].values()) == {"done"}
    assert summary["tool_calls"] == 4
    assert calls.counts == {"web_search": 1, "fetch_page": 1, "summarize": 1, "send_email": 1}
    runtime.verify(summary["run_id"])

    types = event_types(runtime, summary["run_id"])
    assert types[0] == EventType.RUN_CREATED
    assert types.count(EventType.TOOL_INTENT) == 4
    assert types.count(EventType.TOOL_RESULT) == 4
    assert types[-1] == EventType.RUN_COMPLETED

    before = len(types)
    again = asyncio.run(runtime.execute(summary["run_id"]))
    assert again["status"] == STATUS_COMPLETED
    assert len(event_types(runtime, summary["run_id"])) == before
    assert calls.counts["send_email"] == 1


def test_duplicate_submit_is_idempotent(tmp_path: Path) -> None:
    runtime = make_runtime(tmp_path, Calls())
    first = runtime.submit("任务", user_id="u1", org_id="org1", run_id="run_fixed")
    second = runtime.submit("任务", user_id="u1", org_id="org1", run_id="run_fixed")
    assert first == second == "run_fixed"
    created = [e for e in runtime.events("run_fixed") if e.type == EventType.RUN_CREATED]
    assert len(created) == 1


def _registry() -> UserRegistry:
    registry = UserRegistry()
    registry.add_user(User("alice", "org1", Role.ADMIN))
    registry.add_user(User("bob", "org1", Role.OPERATOR))
    registry.add_user(User("carol", "org1", Role.VIEWER))
    registry.add_user(User("dave", "org2", Role.OPERATOR))
    return registry


def test_approval_flow_and_permission_checks(tmp_path: Path) -> None:
    calls = Calls()
    registry = _registry()
    runtime = make_runtime(tmp_path, calls, approval=True, registry=registry)

    summary = asyncio.run(runtime.run("发邮件", user_id="alice", org_id="org1"))
    run_id = summary["run_id"]
    assert summary["status"] == STATUS_WAITING_APPROVAL
    assert calls.counts.get("send_email") is None
    assert summary["steps"]["s4"] == "awaiting_approval"

    carol = registry.get("carol")
    dave = registry.get("dave")
    bob = registry.get("bob")
    assert carol and dave and bob

    with pytest.raises(PermissionError, match="无权审批"):
        asyncio.run(runtime.approve(run_id, "s4", decision="approved", by=carol))
    with pytest.raises(PermissionError, match="org"):
        asyncio.run(runtime.approve(run_id, "s4", decision="approved", by=dave))
    with pytest.raises(ValueError, match="没有待审批"):
        asyncio.run(runtime.approve(run_id, "s2", decision="approved", by=alice_of(registry)))
    with pytest.raises(ValueError, match="decision"):
        asyncio.run(runtime.approve(run_id, "s4", decision="maybe", by=bob))

    done = asyncio.run(runtime.approve(run_id, "s4", decision="approved", by=bob, note="同意"))
    assert done["status"] == STATUS_COMPLETED
    assert calls.counts["send_email"] == 1
    runtime.verify(run_id)

    resolved = [e for e in runtime.events(run_id) if e.type == EventType.APPROVAL_RESOLVED]
    assert len(resolved) == 1
    assert resolved[0].payload["decision"] == "approved"
    assert resolved[0].payload["by"] == "bob"
    # I7：请求与结论各一条
    requested = [e for e in runtime.events(run_id) if e.type == EventType.APPROVAL_REQUESTED]
    assert len(requested) == 1


def alice_of(registry: UserRegistry) -> User:
    user = registry.get("alice")
    assert user is not None
    return user


def test_approval_rejection_cancels_run(tmp_path: Path) -> None:
    calls = Calls()
    registry = _registry()
    runtime = make_runtime(tmp_path, calls, approval=True, registry=registry)
    summary = asyncio.run(runtime.run("发邮件", user_id="alice", org_id="org1"))
    bob = registry.get("bob")
    assert bob
    cancelled = asyncio.run(
        runtime.approve(summary["run_id"], "s4", decision="rejected", by=bob, note="不该发")
    )
    assert cancelled["status"] == STATUS_CANCELLED
    assert "send_email" not in calls.counts
    runtime.verify(summary["run_id"])


def test_approval_timeout_rejects(tmp_path: Path) -> None:
    calls = Calls()
    runtime = make_runtime(tmp_path, calls, approval=True, approval_timeout_s=0)
    summary = asyncio.run(runtime.run("发邮件", user_id="u1", org_id="org1"))
    assert summary["status"] == STATUS_CANCELLED
    assert "send_email" not in calls.counts
    resolved = [
        e for e in runtime.events(summary["run_id"]) if e.type == EventType.APPROVAL_RESOLVED
    ]
    assert resolved and resolved[0].payload["by"] == "timeout"


class CrashAfterSideEffect:
    """故障网关：真实发送成功后抛 WorkerCrash，模拟"副作用已发生、结果未记账"的窗口。"""

    def __init__(self, inner: Gateway) -> None:
        self.inner = inner
        self.tools = inner.tools
        self.side_effects = inner.side_effects
        self.timeout_s = inner.timeout_s
        self.allowed = inner.allowed
        self.user_id = inner.user_id
        self.org_id = inner.org_id

    async def invoke(self, name: str, args: dict[str, Any], *, idempotency_key: str) -> Any:
        result = await self.inner.invoke(name, args, idempotency_key=idempotency_key)
        if name == "send_email":
            raise WorkerCrash("模拟进程在发送邮件后崩溃")
        return result


def test_crash_recovery_does_not_duplicate_side_effect(tmp_path: Path) -> None:
    calls = Calls()
    db = Database(f"sqlite:///{tmp_path / 'crash.db'}")
    ledger = SqliteLedger(db)
    store = SideEffectStore(db)
    inner = make_gateway(calls)
    inner.side_effects = store
    crashing = CrashAfterSideEffect(inner)

    runtime = LocalRuntime(
        db,
        ledger=ledger,
        planner=ScriptedPlanner(with_approval=False),
        gateway=crashing,  # type: ignore[arg-type]
        options=RuntimeOptions(tool_timeout_s=2.0),
    )
    run_id = runtime.submit("发邮件", user_id="u1", org_id="org1")
    with pytest.raises(WorkerCrash):
        asyncio.run(runtime.execute(run_id))
    assert calls.counts["send_email"] == 1
    state = runtime.get_state(run_id)
    assert state.status not in (STATUS_COMPLETED, STATUS_CANCELLED)
    # 崩溃发生在 tool.intent 之后、tool.result 之前
    types = event_types(runtime, run_id)
    assert types.count(EventType.TOOL_INTENT) == 4
    assert types.count(EventType.TOOL_RESULT) == 3

    # "重启进程"：同一数据库、正常网关，重新执行。
    recovered = LocalRuntime(
        db,
        ledger=SqliteLedger(db),
        planner=ScriptedPlanner(with_approval=False),
        gateway=inner,
        options=RuntimeOptions(tool_timeout_s=2.0),
    )
    summary = asyncio.run(recovered.resume(run_id))
    assert summary["status"] == STATUS_COMPLETED
    assert calls.counts["send_email"] == 1, "恢复后不得重复发信"
    recovered.verify(run_id)
    after = event_types(recovered, run_id)
    assert after.count(EventType.TOOL_RESULT) == 4
    assert after.count(EventType.RUN_COMPLETED) == 1
    # 第二次结果来自幂等表
    results = [e for e in recovered.events(run_id) if e.type == EventType.TOOL_RESULT]
    s4 = next(e for e in results if e.payload.get("step_id") == "s4")
    assert s4.payload["result"]["deduped"] is True


def test_viewer_cannot_call_side_effect_tool(tmp_path: Path) -> None:
    calls = Calls()
    registry = _registry()
    runtime = make_runtime(tmp_path, calls, registry=registry)
    summary = asyncio.run(runtime.run("发邮件", user_id="carol", org_id="org1"))
    # carol 是 viewer：计划里的 send_email 不在白名单，步骤失败而不是被执行。
    assert summary["status"] == "failed"
    assert "send_email" not in calls.counts
    failed = [e for e in runtime.events(summary["run_id"]) if e.type == EventType.STEP_FAILED]
    assert failed and "无权" in failed[0].payload["error"]


def test_execute_unknown_run_raises(tmp_path: Path) -> None:
    runtime = make_runtime(tmp_path, Calls())
    with pytest.raises(KeyError):
        asyncio.run(runtime.execute("run_missing"))


class ContextRecordingPlanner:
    """记录规划器实际看到的长期记忆提示块（用于验证 R6 的注入链路）。"""

    def __init__(self) -> None:
        self.contexts: list[str] = []
        self._inner = ScriptedPlanner()

    def plan(self, task: str, *, user_id: str = ""):
        return self._inner.plan(task, user_id=user_id)

    def plan_with_context(self, task: str, context: str, *, user_id: str = ""):
        self.contexts.append(context)
        return self._inner.plan(task, user_id=user_id)


def test_memory_reaches_planner_and_episode_saved_once(tmp_path: Path) -> None:
    planner = ContextRecordingPlanner()
    runtime = make_runtime(tmp_path, Calls(), planner=planner, memory=True)
    assert runtime.memory is not None
    runtime.memory.remember("org1", "u1", Fact(key="偏好", value="回答用中文"))
    runtime.memory.remember("org1", "other", Fact(key="别人的秘密", value="不应出现"))

    summary = asyncio.run(runtime.run("查资料并总结", user_id="u1", org_id="org1"))
    assert summary["status"] == STATUS_COMPLETED
    assert len(planner.contexts) == 1
    assert "回答用中文" in planner.contexts[0]
    assert "别人的秘密" not in planner.contexts[0], "记忆必须按租户隔离"

    episodes = runtime.memory.recall_episodes("org1", "u1")
    assert len(episodes) == 1
    assert "查资料并总结" in episodes[0]["summary"]

    # 完成后重复 execute：journal 命中记忆步骤，情节不会被写第二次。
    asyncio.run(runtime.execute(summary["run_id"]))
    assert len(runtime.memory.recall_episodes("org1", "u1")) == 1


def test_skills_reach_planner_as_reference(tmp_path: Path) -> None:
    """技能包按任务关键词召回，以"参考资料"身份进入规划提示词。"""
    skill = Skill(
        name="web-research",
        description="网页调研流程",
        instructions="先搜索，再抓正文，最后用三句话总结。",
        path=Path("SKILL.md"),
        keywords=("查资料", "调研"),
    )
    planner = ContextRecordingPlanner()
    runtime = make_runtime(
        tmp_path, Calls(), planner=planner, skills=SkillLibrary({skill.name: skill})
    )
    summary = asyncio.run(runtime.run("查资料并总结", user_id="u1", org_id="org1"))
    assert summary["status"] == STATUS_COMPLETED
    assert planner.contexts, "规划器应收到技能提示块"
    assert "web-research" in planner.contexts[0]
    assert "参考指令" in planner.contexts[0]


def test_memory_not_written_for_failed_run(tmp_path: Path) -> None:
    runtime = make_runtime(tmp_path, Calls(), memory=True)
    assert runtime.memory is not None

    # 失败路径：工具抛错，run 不完成，不应沉淀情节。
    async def broken(query: str):
        raise RuntimeError("搜索坏了")

    runtime.gateway.tools["web_search"] = ToolSpec(
        "web_search", required=("query",), fn=broken
    )
    summary = asyncio.run(runtime.run("查资料", user_id="u1", org_id="org1"))
    assert summary["status"] == "failed"
    assert runtime.memory.recall_episodes("org1", "u1") == []


def test_real_process_crash_does_not_duplicate_email(tmp_path: Path) -> None:
    """真实子进程在发信后硬退出：重启恢复不得二次发信。"""
    calls = Calls()
    runtime = make_runtime(tmp_path, calls)
    run_id = runtime.submit("查资料并总结", user_id="u1", org_id="org1")
    runtime.close()  # 先释放 SQLite，子进程才能独占写

    root = Path(__file__).resolve().parents[1]
    env = {**os.environ, "PYTHONPATH": str(root / "src")}
    child = subprocess.run(
        [
            sys.executable,
            str(Path(__file__).with_name("crash_child.py")),
            f"sqlite:///{tmp_path / 'runtime.db'}",
            run_id,
            str(tmp_path),
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=90,
        env=env,
    )
    assert child.returncode == 17, child.stderr
    calls_file = tmp_path / "crash_calls.txt"
    assert calls_file.read_text(encoding="utf-8").split().count("send_email") == 1

    recovered_calls = Calls()
    recovered = make_runtime(tmp_path, recovered_calls)
    summary = asyncio.run(recovered.resume(run_id))
    assert summary["status"] == STATUS_COMPLETED
    # 幂等表命中：恢复进程里 send_email 的真实实现一次都没被调用。
    assert "send_email" not in recovered_calls.counts
    recovered.verify(run_id)
    results = [e for e in recovered.events(run_id) if e.type == EventType.TOOL_RESULT]
    s4 = next(e for e in results if e.payload.get("step_id") == "s4")
    assert s4.payload["result"]["deduped"] is True




def test_cancel_running_run_marks_cancelled(tmp_path: Path) -> None:
    runtime = make_runtime(tmp_path, Calls())
    try:
        run_id = runtime.submit("取消测试", user_id="alice", org_id="default")
        summary = runtime.cancel(run_id, by="alice", reason="用户取消测试")
        assert summary["status"] == "cancelled"
        types = [event.type for event in runtime.events(run_id)]
        assert EventType.RUN_CANCELLED in types
        # 重复取消幂等
        again = runtime.cancel(run_id, by="alice", reason="再取消一次")
        assert again["status"] == "cancelled"
        assert [e.type for e in runtime.events(run_id)].count(EventType.RUN_CANCELLED) == 1
    finally:
        runtime.close()


def test_cancel_completed_run_is_noop(tmp_path: Path) -> None:
    runtime = make_runtime(tmp_path, Calls())
    try:
        summary = asyncio.run(runtime.run("正常任务", user_id="alice", org_id="default"))
        assert summary["status"] == "completed"
        after = runtime.cancel(summary["run_id"], reason="迟到取消")
        assert after["status"] == "completed"
    finally:
        runtime.close()

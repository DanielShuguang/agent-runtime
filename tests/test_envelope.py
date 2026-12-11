"""边界信封与执行入口接入的测试：信封不能只写在文档里。"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from agent_runtime.audit.db import Database
from agent_runtime.config import Config, Envelope
from agent_runtime.domain.events import EventType
from agent_runtime.runtime.local import LocalRuntime
from agent_runtime.runtime.planner import Plan, ScriptedPlanner, Step
from agent_runtime.tools.gateway import Gateway
from agent_runtime.tools.mcp import discover_servers


def _make_runtime(tmp_path: Path, envelope: Envelope) -> tuple[Database, LocalRuntime]:
    db = Database(f"sqlite:///{tmp_path / 'envelope.db'}")
    return db, LocalRuntime(db, config=Config(envelope=envelope))


def test_max_users_and_orgs_are_enforced(tmp_path: Path) -> None:
    envelope = Envelope(max_users=2, max_orgs=1)
    db, runtime = _make_runtime(tmp_path, envelope)
    try:
        runtime.submit("任务一", user_id="alice", org_id="default")
        runtime.submit("任务二", user_id="bob", org_id="default")
        with pytest.raises(ValueError, match="用户数已达信封上限 2"):
            runtime.submit("任务三", user_id="carol", org_id="default")
        with pytest.raises(ValueError, match="组织数已达信封上限 1"):
            runtime.submit("任务四", user_id="alice", org_id="another")
    finally:
        db.close()


def test_max_runs_per_day_is_enforced(tmp_path: Path) -> None:
    db, runtime = _make_runtime(tmp_path, Envelope(max_runs_per_day=2, max_users=10))
    try:
        runtime.submit("任务一", user_id="alice", org_id="default")
        runtime.submit("任务二", user_id="alice", org_id="default")
        with pytest.raises(ValueError, match="今日 run 数已达信封上限 2"):
            runtime.submit("任务三", user_id="alice", org_id="default")
    finally:
        db.close()


def test_max_tools_is_enforced(tmp_path: Path) -> None:
    db = Database(f"sqlite:///{tmp_path / 'tools.db'}")
    try:
        with pytest.raises(ValueError, match="超过信封上限 2"):
            LocalRuntime(db, config=Config(envelope=Envelope(max_tools=2)))
    finally:
        db.close()


def test_max_mcp_servers_is_enforced() -> None:
    class _Adapter:
        def __init__(self, name: str) -> None:
            self.server_name = name

        async def discover(self):
            return []

    with pytest.raises(ValueError, match="MCP server 4 个超过信封上限 3"):
        asyncio.run(discover_servers([_Adapter(f"s{i}") for i in range(4)]))


def test_run_seconds_budget_emits_event_and_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def web_search(query: str, limit: int = 5) -> dict:
        return {"query": query, "items": []}

    planner = _OneStepPlanner("web_search")
    db = Database(f"sqlite:///{tmp_path / 'budget.db'}")
    gateway = Gateway(
        {"web_search": __import__("agent_runtime.tools.gateway", fromlist=["ToolSpec"]).ToolSpec(
            name="web_search", required=("query",), fn=web_search
        )},
        allowed=frozenset({"web_search"}),
        timeout_s=30,
    )
    runtime = LocalRuntime(
        db,
        planner=planner,
        gateway=gateway,
        config=Config(envelope=Envelope(max_run_seconds=1)),
    )
    try:
        run_id = runtime.submit("预算测试", user_id="alice", org_id="default")

        from agent_runtime.runtime import budget

        monkeypatch.setattr(budget, "now_utc", lambda: budget.datetime.now(budget.UTC))
        # 不依赖真实等待：把起点当作 10 秒前，模拟长任务。
        real_elapsed = budget.elapsed_seconds

        def fake_elapsed(ledger, run_id, *, now=None):
            return 10.0

        monkeypatch.setattr(budget, "elapsed_seconds", fake_elapsed)
        out = asyncio.run(runtime.execute(run_id))
        assert out["status"] == "failed"
        types = [event.type for event in runtime.events(run_id)]
        assert EventType.BUDGET_EXCEEDED in types
        assert EventType.RUN_FAILED in types
        exceeded = next(e for e in runtime.events(run_id) if e.type == EventType.BUDGET_EXCEEDED)
        assert exceeded.payload["reason"] == "run_seconds"
        assert exceeded.payload["limit"] == 1
        assert real_elapsed is not None
    finally:
        db.close()


class _OneStepPlanner:
    def __init__(self, tool: str) -> None:
        self.tool = tool

    def plan(self, task: str) -> Plan:
        return Plan(
            steps=[
                Step("s1", tool=self.tool, args={"query": task}),
                Step("s2", kind="finalize"),
            ]
        )

    def revise(self, task: str, feedback: str):
        return self.plan(task)


def test_mcp_runtime_has_memory_and_skills(tmp_path: Path) -> None:
    from agent_runtime import mcp_server

    skills_dir = tmp_path / "skills"
    runtime = mcp_server._open_runtime(
        tmp_path / "mcp.db", approval=False, users_file=None, skills_dir=skills_dir
    )
    try:
        assert runtime.memory is not None
        assert runtime.skills is not None
    finally:
        runtime.close()


def test_cli_runtime_has_memory_and_skills(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_runtime import cli
    from agent_runtime.tools.permissions import UserRegistry

    skills_dir = tmp_path / "skills"
    (skills_dir / "demo").mkdir(parents=True)
    (skills_dir / "demo" / "SKILL.md").write_text(
        "---\nname: demo\ndescription: 演示技能\nkeywords: 演示\n---\n正文\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(cli, "default_skills_dir", lambda: skills_dir)
    runtime = cli._open_runtime(
        db_url=f"sqlite:///{tmp_path / 'cli.db'}",
        registry=UserRegistry(),
        planner=ScriptedPlanner(),
    )
    try:
        assert runtime.memory is not None
        assert runtime.skills is not None
        assert runtime.skills.names() == ["demo"]
    finally:
        runtime.close()


def test_quota_is_atomic_under_concurrent_submit(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor

    db, runtime = _make_runtime(tmp_path, Envelope(max_runs_per_day=3, max_users=10))
    outcomes: list[str] = []

    def submit(index: int) -> None:
        try:
            runtime.submit(f"并发任务{index}", user_id="alice", org_id="default")
            outcomes.append("ok")
        except ValueError:
            outcomes.append("rejected")

    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(submit, range(8)))
        assert outcomes.count("ok") == 3
        assert outcomes.count("rejected") == 5
        assert len(runtime.ledger.runs()) == 3
    finally:
        db.close()

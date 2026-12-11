"""R4 Restate 适配层测试。

这些测试**不联网、不依赖 Restate 服务端/Docker/WSL**。Restate 1.6.0 的
``create_test_harness`` 需要 hypercorn + testcontainers + httpx2 + Docker，在
Windows/Python 3.14 的当前环境不可用（详见 docs/10）；因此这里用假
``restate.Context`` 验证鸭子类型映射，用 monkeypatch 的 ``select`` 验证 durable
promise 的超时分支。真实 Restate 服务器路径未执行。
"""

from __future__ import annotations

import asyncio
import inspect
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("restate")
pytest.importorskip("agent_runtime.runtime.restate_app")

from agent_runtime.audit.db import Database
from agent_runtime.audit.durable import WorkerCrash
from agent_runtime.audit.ledger import SqliteLedger
from agent_runtime.audit.side_effects import SideEffectStore
from agent_runtime.config import Config
from agent_runtime.domain.events import EventType
from agent_runtime.runtime import restate_app
from agent_runtime.runtime.planner import ScriptedPlanner
from agent_runtime.runtime.restate_app import (
    RestateDurableContext,
    build_deps,
    run_agent_restate,
)
from agent_runtime.runtime.workflows import RunRequest, RuntimeDeps
from agent_runtime.tools.builtin import BUILTIN_TOOLS
from agent_runtime.tools.gateway import Gateway, ToolSpec
from agent_runtime.tools.permissions import Role, User, UserRegistry


class FakePromise:
    """最小 durable promise：可 await、可被 shared handler resolve。"""

    def __init__(self, payload: Any = None) -> None:
        self.payload = payload
        self.resolved: list[Any] = []

    async def _value(self) -> Any:
        return self.payload

    def value(self) -> Any:
        return self._value()

    async def resolve(self, value: Any) -> None:
        self.resolved.append(value)
        self.payload = value


class FakeContext:
    """记录 ``run`` 调用、按 name 缓存 journal 的假 Restate Context。"""

    def __init__(
        self,
        *,
        journal: dict[str, Any] | None = None,
        promises: dict[str, Any] | None = None,
        key: str = "",
    ) -> None:
        self.journal = dict(journal or {})
        self.promises = dict(promises or {})
        self._key = key
        self.executed: list[str] = []
        self.sleeps: list[Any] = []
        self.promise_calls: list[str] = []
        self.promises_created: list[tuple[str, FakePromise]] = []

    async def run(self, name: str, action: Any) -> Any:
        if name in self.journal:
            return self.journal[name]
        result = action()
        if inspect.isawaitable(result):
            result = await result
        self.journal[name] = result
        self.executed.append(name)
        return result

    def key(self) -> str:
        return self._key

    def promise(self, name: str) -> FakePromise:
        self.promise_calls.append(name)
        promise = FakePromise(self.promises.get(name))
        self.promises_created.append((name, promise))
        return promise

    def sleep(self, delta: Any) -> tuple[str, float]:
        self.sleeps.append(delta)
        return ("sleep", float(delta.total_seconds()))


def _patch_select(monkeypatch: pytest.MonkeyPatch, *, timeout: bool) -> None:
    async def fake_select(**futures: Any) -> list[Any]:
        if timeout:
            signal = futures["signal"]
            if inspect.iscoroutine(signal):
                signal.close()
            return ["timeout", None]
        return ["signal", await futures["signal"]]

    monkeypatch.setattr(restate_app, "select", fake_select)


def _make_gateway_and_deps(
    tmp_path: Path,
    *,
    with_approval: bool = False,
) -> tuple[Database, SqliteLedger, RuntimeDeps, Counter[str]]:
    db = Database(f"sqlite:///{tmp_path / 'restate.db'}")
    ledger = SqliteLedger(db)
    calls: Counter[str] = Counter()

    async def web_search(query: str) -> dict[str, Any]:
        calls["web_search"] += 1
        return {"items": [{"url": "https://example.test/a", "title": query}]}

    async def fetch_page(url: str) -> dict[str, Any]:
        calls["fetch_page"] += 1
        return {"url": url, "text": f"正文：{url}"}

    async def summarize(text: str) -> dict[str, Any]:
        calls["summarize"] += 1
        return {"summary": f"摘要：{text}"}

    async def send_email(to: str, body: str) -> dict[str, Any]:
        calls["send_email"] += 1
        return {"external_id": "mail_restate_test", "to": to, "body": body, "mode": "outbox"}

    specs = {
        "web_search": ToolSpec(name="web_search", required=("query",), fn=web_search),
        "fetch_page": ToolSpec(name="fetch_page", required=("url",), fn=fetch_page),
        "summarize": ToolSpec(name="summarize", required=("text",), fn=summarize),
        "send_email": ToolSpec(
            name="send_email",
            required=("to", "body"),
            side_effect=True,
            requires_approval=True,
            fn=send_email,
        ),
    }
    gateway = Gateway(
        tools=specs,
        allowed=frozenset(specs),
        user_id="u1",
        org_id="default",
        side_effects=SideEffectStore(db),
    )
    config = Config(database_url=f"sqlite:///{tmp_path / 'restate.db'}")
    deps = RuntimeDeps(
        ledger=ledger,
        gateway=gateway,
        planner=ScriptedPlanner(with_approval=with_approval),
        approval_timeout_s=5.0,
        config=config,
    )
    return db, ledger, deps, calls


def _request(run_id: str = "run_restate_test") -> RunRequest:
    return RunRequest(run_id=run_id, task="调研 Restate 适配层", user_id="u1", org_id="default")


def test_run_maps_sync_and_async_and_replays() -> None:
    async def scenario() -> tuple[list[tuple[str, int, int]], list[str]]:
        fake = FakeContext()
        adapter = RestateDurableContext(fake)
        seen: list[tuple[str, int, int]] = []

        def sync_action(x: int, *, y: int) -> dict[str, int]:
            seen.append(("sync", x, y))
            return {"sum": x + y}

        async def async_action(x: int, *, y: int) -> dict[str, int]:
            seen.append(("async", x, y))
            return {"sum": x + y}

        assert await adapter.run("sync", sync_action, 1, y=2) == {"sum": 3}
        assert await adapter.run("async", async_action, 1, y=2) == {"sum": 3}
        # 同名 run 命中 journal，不再执行 action
        assert await adapter.run("sync", sync_action, 9, y=9) == {"sum": 3}
        return seen, fake.executed

    seen, executed = asyncio.run(scenario())
    assert seen == [("sync", 1, 2), ("async", 1, 2)]
    assert executed == ["sync", "async"]


def test_run_normalizes_non_json_result_like_local_journal() -> None:
    @dataclass
    class Payload:
        value: int

    async def scenario() -> Any:
        adapter = RestateDurableContext(FakeContext())
        return await adapter.run("normalize", lambda: Payload(3))

    # Restate DefaultSerde 无类型提示时直接 json.dumps(Event) 会失败；适配层用
    # default=str 归一化，语义与 LocalDurableContext 的 journal 一致。
    assert asyncio.run(scenario()).endswith("Payload(value=3)")


def test_promise_without_timeout_returns_signal() -> None:
    async def scenario() -> FakeContext:
        fake = FakeContext(promises={"approve:s4": {"decision": "approved", "by": "alice"}})
        adapter = RestateDurableContext(fake)
        assert await adapter.promise("approve:s4") == {"decision": "approved", "by": "alice"}
        return fake

    fake = asyncio.run(scenario())
    assert fake.promise_calls == ["approve:s4"]
    assert fake.sleeps == []


def test_promise_timeout_uses_durable_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_select(monkeypatch, timeout=True)

    async def scenario() -> FakeContext:
        fake = FakeContext()
        adapter = RestateDurableContext(fake)
        with pytest.raises(TimeoutError, match="超时"):
            await adapter.promise("approve:s4", timeout_s=1.5)
        return fake

    fake = asyncio.run(scenario())
    assert fake.promise_calls == ["approve:s4"]
    assert len(fake.sleeps) == 1
    assert float(fake.sleeps[0].total_seconds()) == 1.5


def test_promise_select_returns_signal_when_timeout_not_reached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_select(monkeypatch, timeout=False)

    async def scenario() -> Any:
        fake = FakeContext(promises={"approve:s4": {"decision": "rejected", "by": "bob"}})
        adapter = RestateDurableContext(fake)
        return await adapter.promise("approve:s4", timeout_s=30)

    assert asyncio.run(scenario()) == {"decision": "rejected", "by": "bob"}


def test_build_deps_wires_sqlite_and_builtin_tools(tmp_path: Path) -> None:
    config = Config(
        database_url=f"sqlite:///{tmp_path / 'configured.db'}",
        approval_timeout_s=77,
    )
    deps = build_deps(config)
    try:
        assert Path(deps.ledger.db.path) == tmp_path / "configured.db"
        assert set(deps.gateway.tools) == set(BUILTIN_TOOLS)
        assert deps.gateway.allowed == frozenset(BUILTIN_TOOLS)
        assert deps.approval_timeout_s == 77.0
        assert isinstance(deps.planner, ScriptedPlanner)
        assert deps.registry is None
        assert deps.config is config
    finally:
        deps.ledger.db.close()

    override = build_deps(config, db_path=str(tmp_path / "override.db"))
    try:
        assert Path(override.ledger.db.path) == tmp_path / "override.db"
    finally:
        override.ledger.db.close()

    # approval=True 时第 4 步需要审批，这是 Restate approve handler 的实测入口。
    approval = build_deps(config, approval=True)
    try:
        plan = approval.planner.plan("测试审批计划")
        assert [step.step_id for step in plan.steps] == ["s1", "s2", "s3", "s4", "s5"]
        assert plan.steps[3].requires_approval is True
        assert plan.steps[3].tool == "send_email"
    finally:
        approval.ledger.db.close()

    # 长任务模式：slow_steps 个 slow_probe 步骤，工具已注册。
    slow = build_deps(config, slow_seconds=0.01, slow_steps=3)
    try:
        assert "slow_probe" in slow.gateway.tools
        plan = slow.planner.plan("长任务")
        assert [step.tool for step in plan.steps] == ["slow_probe"] * 3
    finally:
        slow.ledger.db.close()


def test_agent_run_workflow_handler_uses_injected_deps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_select(monkeypatch, timeout=False)
    db, _ledger, deps, calls = _make_gateway_and_deps(tmp_path, with_approval=True)
    workflow = restate_app.AgentRun(deps=deps)

    async def scenario() -> dict[str, Any]:
        fake = FakeContext(
            key="run_restate_handler",
            promises={"approve:s4": {"decision": "approved", "by": "alice"}},
        )
        return await workflow.run(
            fake,
            {
                "run_id": "run_restate_handler",
                "task": "通过 workflow handler 执行",
                "user_id": "u1",
                "org_id": "default",
            },
        )

    try:
        out = asyncio.run(scenario())
        assert out["status"] == "completed"
        assert calls["send_email"] == 1
    finally:
        db.close()


def test_agent_run_workflow_handler_rejects_bad_request() -> None:
    workflow = restate_app.AgentRun()

    async def scenario() -> None:
        with pytest.raises(restate_app.TerminalError):
            await workflow.run(FakeContext(), {"run_id": "only-run-id"})

    asyncio.run(scenario())


def test_agent_run_workflow_handler_rejects_key_mismatch() -> None:
    workflow = restate_app.AgentRun()

    async def scenario() -> None:
        with pytest.raises(restate_app.TerminalError, match="workflow key"):
            await workflow.run(
                FakeContext(key="another-key"),
                {"run_id": "run-1", "task": "任务"},
            )

    asyncio.run(scenario())


def test_run_agent_restate_end_to_end_five_steps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_select(monkeypatch, timeout=False)
    db, ledger, deps, calls = _make_gateway_and_deps(tmp_path, with_approval=True)
    req = _request("run_restate_five")

    async def scenario() -> tuple[FakeContext, dict[str, Any]]:
        fake = FakeContext(promises={"approve:s4": {"decision": "approved", "by": "alice"}})
        out = await run_agent_restate(fake, req, deps)
        return fake, out

    try:
        fake, out = asyncio.run(scenario())
        assert out["status"] == "completed"
        assert out["steps"] == {f"s{i}": "done" for i in range(1, 6)}
        assert out["tool_calls"] == 4
        assert calls == Counter(
            {"web_search": 1, "fetch_page": 1, "summarize": 1, "send_email": 1}
        )
        assert fake.promise_calls == ["approve:s4"]
        expected = {"plan", "result:s5"}
        for sid in ("s1", "s2", "s3", "s4"):
            expected |= {f"intent:{sid}", f"call:{sid}", f"result:{sid}"}
        assert set(fake.journal) == expected

        events = ledger.read(req.run_id)
        types = [event.type for event in events]
        assert types[0] == EventType.RUN_CREATED
        assert EventType.PLAN_READY in types
        assert types.count(EventType.STEP_COMPLETED) == 5
        approval = [e for e in events if e.type == EventType.APPROVAL_RESOLVED][-1]
        assert approval.payload["decision"] == "approved"
        assert approval.payload["by"] == "alice"
        assert ledger.state(req.run_id).status == "completed"
    finally:
        db.close()


def test_approval_rejected_cancels_before_side_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_select(monkeypatch, timeout=False)
    db, ledger, deps, calls = _make_gateway_and_deps(tmp_path, with_approval=True)
    req = _request("run_restate_rejected")

    async def scenario() -> dict[str, Any]:
        fake = FakeContext(promises={"approve:s4": {"decision": "rejected", "by": "bob"}})
        return await run_agent_restate(fake, req, deps)

    try:
        out = asyncio.run(scenario())
        assert out["status"] == "cancelled"
        assert calls["send_email"] == 0
        assert "s5" not in out["steps"] or out["steps"]["s5"] == "pending"
        events = ledger.read(req.run_id)
        approval = [e for e in events if e.type == EventType.APPROVAL_RESOLVED][-1]
        assert approval.payload["decision"] == "rejected"
        assert ledger.state(req.run_id).status == "cancelled"
    finally:
        db.close()


def test_approval_timeout_rejects_and_cancels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_select(monkeypatch, timeout=True)
    db, ledger, deps, calls = _make_gateway_and_deps(tmp_path, with_approval=True)
    req = _request("run_restate_timeout")

    async def scenario() -> dict[str, Any]:
        return await run_agent_restate(FakeContext(), req, deps)

    try:
        out = asyncio.run(scenario())
        assert out["status"] == "cancelled"
        assert calls["send_email"] == 0
        events = ledger.read(req.run_id)
        approval = [e for e in events if e.type == EventType.APPROVAL_RESOLVED][-1]
        assert approval.payload["decision"] == "rejected"
        assert approval.payload["by"] == "timeout"
        assert "未审批" in approval.payload["note"]
        assert "自动拒绝" in approval.payload["note"]
    finally:
        db.close()


class _CrashGateway:
    """只实现 invoke：第一次 send_email 抛 WorkerCrash，模拟进程死亡。"""

    def __init__(self) -> None:
        self.attempts: Counter[str] = Counter()
        self.sent = 0
        self._crash_once = True

    async def invoke(
        self,
        name: str,
        args: dict[str, Any],
        *,
        idempotency_key: str,
    ) -> Any:
        self.attempts[name] += 1
        if name == "web_search":
            return {"items": [{"url": "https://example.test/a"}]}
        if name == "fetch_page":
            return {"url": args.get("url"), "text": "正文"}
        if name == "summarize":
            return {"summary": "摘要"}
        if name == "send_email":
            if self._crash_once:
                self._crash_once = False
                raise WorkerCrash("模拟 Restate worker 崩溃")
            self.sent += 1
        return {"tool": name, "ok": True, "idempotency_key": idempotency_key}


def test_crash_replay_does_not_repeat_completed_side_effects(tmp_path: Path) -> None:
    db = Database(f"sqlite:///{tmp_path / 'crash.db'}")
    ledger = SqliteLedger(db)
    gateway = _CrashGateway()
    deps = RuntimeDeps(
        ledger=ledger,
        gateway=gateway,  # type: ignore[arg-type]
        planner=ScriptedPlanner(with_approval=False),
        approval_timeout_s=5.0,
        config=Config(database_url=f"sqlite:///{tmp_path / 'crash.db'}"),
    )
    req = _request("run_restate_crash")

    async def scenario() -> tuple[list[str], dict[str, Any], FakeContext]:
        fake = FakeContext()
        with pytest.raises(WorkerCrash):
            await run_agent_restate(fake, req, deps)
        first_executed = list(fake.executed)
        out = await run_agent_restate(fake, req, deps)
        return first_executed, out, fake

    try:
        first_executed, out, fake = asyncio.run(scenario())
        assert "call:s1" in first_executed
        assert "call:s4" not in first_executed  # 在 call:s4 处崩溃

        # 第二次调用（Restate 重试语义）：plan 与 s1–s3 的 result 由 journal
        # 命中，intent:s4 也命中，只重新执行 call:s4 / result:s4，以及收尾的
        # result:s5。
        second_executed = fake.executed[len(first_executed) :]
        assert second_executed == ["call:s4", "result:s4", "result:s5"]
        assert gateway.attempts["web_search"] == 1
        assert gateway.attempts["fetch_page"] == 1
        assert gateway.attempts["summarize"] == 1
        assert gateway.attempts["send_email"] == 2  # 失败那次 + 成功那次
        assert gateway.sent == 1  # 外部副作用只发生一次
        assert out["status"] == "completed"
        assert out["steps"] == {f"s{i}": "done" for i in range(1, 6)}
    finally:
        db.close()


def test_workflow_binding_and_approve_handler(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert restate_app.agent_run.handlers["run"].kind == "workflow"
    assert restate_app.agent_run.handlers["approve"].kind == "shared"
    assert restate_app.endpoint is restate_app.app
    assert callable(restate_app.app)

    deps = build_deps(
        Config(database_url=f"sqlite:///{tmp_path / 'approve.db'}", approval_timeout_s=60),
        approval=True,
    )
    run_id = "run_approve_handler"
    plan = ScriptedPlanner(with_approval=True).plan("审批 handler")
    deps.ledger.append(run_id, EventType.RUN_CREATED, {"task": "t", "user_id": "u1", "org_id": "default"})
    deps.ledger.append(run_id, EventType.RUN_CLAIMED, {"fence": 1, "worker": "test"})
    deps.ledger.append(
        run_id,
        EventType.PLAN_READY,
        {"plan": [step.as_dict() for step in plan.steps], "model": "scripted", "harness": "test"},
    )
    deps.ledger.append(
        run_id,
        EventType.APPROVAL_REQUESTED,
        {"step_id": "s4", "action": "send_email", "risk": "high"},
    )
    monkeypatch.setattr(restate_app.agent_run, "_deps", deps, raising=False)

    async def scenario() -> FakeContext:
        fake = FakeContext(key=run_id)
        result = await restate_app.agent_run.approve(
            fake,
            {
                "run_id": run_id,
                "step_id": "s4",
                "decision": "approved",
                "by": "alice",
                "org_id": "default",
            },
        )
        assert result == {"step_id": "s4", "decision": "approved", "signal": "approve:s4"}
        return fake

    fake = asyncio.run(scenario())
    assert fake.promise_calls == ["approve:s4"]
    assert fake.promises_created[0][1].resolved[0]["by"] == "alice"
    deps.ledger.db.close()


def test_approve_handler_rejects_when_run_not_waiting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    deps = build_deps(Config(database_url=f"sqlite:///{tmp_path / 'notwaiting.db'}"))
    run_id = "run_not_waiting"
    deps.ledger.append(
        run_id, EventType.RUN_CREATED, {"task": "t", "user_id": "u1", "org_id": "default"}
    )
    monkeypatch.setattr(restate_app.agent_run, "_deps", deps, raising=False)

    async def scenario() -> None:
        with pytest.raises(restate_app.TerminalError, match="没有待审批"):
            await restate_app.agent_run.approve(
                FakeContext(key=run_id),
                {"run_id": run_id, "step_id": "s4", "decision": "approved", "by": "alice"},
            )

    asyncio.run(scenario())
    deps.ledger.db.close()


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"step_id": "s4", "decision": "maybe"},
        "not-a-dict",
    ],
)
def test_approve_handler_rejects_invalid_payload(payload: Any) -> None:
    async def scenario() -> None:
        with pytest.raises(restate_app.TerminalError):
            await restate_app.agent_run.approve(FakeContext(), payload)

    asyncio.run(scenario())


def test_run_rejects_missing_or_invalid_token_when_registry_configured(
    tmp_path: Path,
) -> None:
    registry = UserRegistry()
    token = registry.add_user(User("alice", "default", Role.OPERATOR, "Alice"))
    deps = build_deps(
        Config(database_url=f"sqlite:///{tmp_path / 'auth.db'}"),
        registry=registry,
    )
    req = RunRequest("run_auth", "任务", "spoof", "default", token="")
    out = asyncio.run(run_agent_restate(FakeContext(), req, deps))
    assert out["status"] == "rejected"
    assert "token" in out["error"]
    assert deps.ledger.state("run_auth").event_count == 0

    req = RunRequest("run_auth", "任务", "spoof", "default", token="bad-token")
    out = asyncio.run(run_agent_restate(FakeContext(), req, deps))
    assert out["status"] == "rejected"
    assert token  # 合法 token 已生成，只是本次故意用错
    deps.ledger.db.close()


def test_run_rejects_org_mismatch_when_registry_configured(tmp_path: Path) -> None:
    registry = UserRegistry()
    token = registry.add_user(User("alice", "org-a", Role.OPERATOR, "Alice"))
    deps = build_deps(
        Config(database_url=f"sqlite:///{tmp_path / 'auth-org.db'}"),
        registry=registry,
    )
    req = RunRequest("run_auth_org", "任务", "alice", "org-b", token=token)
    out = asyncio.run(run_agent_restate(FakeContext(), req, deps))
    assert out["status"] == "rejected"
    assert "组织" in out["error"]
    deps.ledger.db.close()


def test_approve_requires_operator_role_when_registry_configured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = UserRegistry()
    viewer_token = registry.add_user(User("viewer", "default", Role.VIEWER, "Viewer"))
    deps = build_deps(
        Config(database_url=f"sqlite:///{tmp_path / 'approve-auth.db'}", approval_timeout_s=60),
        approval=True,
        registry=registry,
    )
    run_id = "run_approve_auth"
    plan = ScriptedPlanner(with_approval=True).plan("审批鉴权")
    deps.ledger.append(run_id, EventType.RUN_CREATED, {"task": "t", "user_id": "viewer", "org_id": "default"})
    deps.ledger.append(run_id, EventType.RUN_CLAIMED, {"fence": 1, "worker": "test"})
    deps.ledger.append(
        run_id,
        EventType.PLAN_READY,
        {"plan": [step.as_dict() for step in plan.steps], "model": "scripted", "harness": "test"},
    )
    deps.ledger.append(
        run_id,
        EventType.APPROVAL_REQUESTED,
        {"step_id": "s4", "action": "send_email", "risk": "high"},
    )
    monkeypatch.setattr(restate_app.agent_run, "_deps", deps, raising=False)

    async def scenario() -> None:
        with pytest.raises(restate_app.TerminalError, match="无权审批"):
            await restate_app.agent_run.approve(
                FakeContext(key=run_id),
                {
                    "run_id": run_id,
                    "step_id": "s4",
                    "decision": "approved",
                    "by": "viewer",
                    "token": viewer_token,
                },
            )

    try:
        asyncio.run(scenario())
    finally:
        deps.ledger.db.close()

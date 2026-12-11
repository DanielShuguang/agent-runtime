"""本地编排入口：把账本、durable 内核、网关、审批串成一个可运行的 runtime。

对应 docs/01 的 ``SubmitRun`` / ``ResumeRun`` / ``ResolveApproval`` 三个入口，只是把
Restate 的 ``ctx`` 换成了 :class:`~agent_runtime.audit.durable.LocalDurableContext`。
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from ..audit.db import Database
from ..audit.durable import LocalDurableContext, Suspended, WorkerCrash
from ..audit.ledger import Ledger, SqliteLedger
from ..audit.side_effects import SideEffectStore
from ..config import Config
from ..domain.events import EventType, InvariantError
from ..domain.state import STATUS_COMPLETED, STATUS_WAITING_APPROVAL, RunState
from ..llm import estimate_cost
from ..memory.store import MemoryStore
from ..tools.builtin import BUILTIN_TOOLS
from ..tools.gateway import Gateway
from ..tools.permissions import User, UserRegistry
from .gates import APPROVAL_SIGNAL
from .planner import ScriptedPlanner
from .recording import record_once
from .workflows import RunRequest, RuntimeDeps, run_agent, summarize


@dataclass(slots=True)
class RuntimeOptions:
    """可选注入。默认值面向"单机开发/评测"，生产由宿主替换。"""

    approval_timeout_s: float = 24 * 60 * 60
    tool_timeout_s: float = 300.0


#: 同一 run 的进程内串行锁。跨进程仍由 SQLite 写锁 + 账本不变量兜底；这里解决
#: "同一进程误开两个 LocalRuntime / 并发 execute" 导致真实副作用双发的问题。
_RUN_LOCKS: dict[tuple[int, str], asyncio.Lock] = {}


def _execution_lock(run_id: str) -> asyncio.Lock:
    key = (id(asyncio.get_running_loop()), run_id)
    return _RUN_LOCKS.setdefault(key, asyncio.Lock())


class LocalRuntime:
    """本地可运行的 Agent Runtime（Restate 断网或未部署时的 B 方案）。"""

    def __init__(
        self,
        db: Database,
        *,
        ledger: Ledger | None = None,
        planner: Any = None,
        gateway: Gateway | None = None,
        registry: UserRegistry | None = None,
        config: Config | None = None,
        options: RuntimeOptions | None = None,
        side_effects: SideEffectStore | None = None,
        gateway_factory: Any = None,
        memory: MemoryStore | None = None,
        skills: Any = None,
    ) -> None:
        self.db = db
        self.ledger = ledger or SqliteLedger(db)
        self.planner = planner or ScriptedPlanner()
        self.registry = registry
        self.config = config or Config()
        self.options = options or RuntimeOptions()
        self.memory = memory
        self.skills = skills
        self.side_effects = side_effects or SideEffectStore(db)
        self.gateway = gateway or Gateway(
            BUILTIN_TOOLS,
            allowed=frozenset(BUILTIN_TOOLS),
            side_effects=self.side_effects,
            timeout_s=self.options.tool_timeout_s,
        )
        #: 测试钩子：按用户构造网关（例如包一层"调用后崩溃"的故障网关）。
        self.gateway_factory = gateway_factory
        self.config.envelope.check_tools(len(self.gateway.allowed))

    # ---- 构造只读视图 -------------------------------------------------------

    @property
    def state(self) -> Any:
        return _StateAccessor(self.ledger)

    def get_state(self, run_id: str) -> RunState:
        return self.ledger.state(run_id)

    def events(self, run_id: str) -> list[Any]:
        return self.ledger.read(run_id)

    def verify(self, run_id: str) -> None:
        self.ledger.verify_chain(run_id)

    def close(self) -> None:
        """释放数据库连接（评测批量跑时显式回收，避免 Windows 文件占用）。"""
        self.db.close()

    # ---- 提交与执行 ---------------------------------------------------------

    def submit(
        self,
        task: str,
        *,
        user_id: str,
        org_id: str,
        run_id: str | None = None,
    ) -> str:
        """提交任务并返回 run_id。**不执行**——执行是 ``execute``，两者可分开重试。"""
        if not task or not task.strip():
            raise ValueError("任务描述不能为空")
        if run_id is None:
            run_id = f"run_{uuid.uuid4().hex[:12]}"
        else:
            existing = self.ledger.state(run_id)
            if existing.event_count:
                # 重试同一任务保持幂等；同一 run_id 换任务必须报错，不能静默丢弃。
                if existing.task == task:
                    return run_id
                raise ValueError(f"run_id 已存在且任务内容不同：{run_id}")
        user = self._authenticate(user_id, org_id)
        # 计划还没生成，先按 1 步预检信封；生成计划后再按真实步数校验一次。
        self.config.envelope.check_run(steps=1, user_id=user.id, org_id=user.org_id)
        # 配额统计与 event 写入必须同一事务：BEGIN IMMEDIATE 先拿写锁，
        # 跨进程并发提交时“先查后写”的窗口被关掉。
        with self.db.tx():
            self._check_tenant_envelope(user)
            record_once(
                self.ledger,
                run_id,
                EventType.RUN_CREATED,
                {"task": task, "user_id": user.id, "org_id": user.org_id},
                actor=user.id,
            )
        return run_id

    async def execute(self, run_id: str) -> dict[str, Any]:
        """执行（或恢复）一个 run，返回稳定摘要。挂起时状态为 waiting_approval。"""
        async with _execution_lock(run_id):
            return await self._execute_locked(run_id)

    async def _execute_locked(self, run_id: str) -> dict[str, Any]:
        state = self.ledger.state(run_id)
        if state.event_count == 0:
            raise KeyError(f"run 不存在：{run_id}")
        if state.is_terminal:
            return self._with_usage(run_id, summarize(state))
        user = self._authenticate(state.user_id, state.org_id)
        gateway = self._gateway_for(user)
        ctx = LocalDurableContext(self.db, run_id, self.ledger)
        deps = RuntimeDeps(
            ledger=self.ledger,
            gateway=gateway,
            planner=self.planner,
            approval_timeout_s=self.options.approval_timeout_s,
            registry=self.registry,
            config=self.config,
            memory_prompt=self._memory_prompt(state.org_id, state.user_id),
            skills_prompt=self._skills_prompt(state.task),
        )
        request = RunRequest(run_id=run_id, task=state.task, user_id=state.user_id, org_id=state.org_id)
        try:
            summary = await run_agent(ctx, request, deps)
            # 只有真正完成才沉淀情节记忆；重放时 journal 命中，不会写第二次。
            if summary.get("status") == STATUS_COMPLETED:
                await self._remember_episode(ctx, request, summary)
            return self._with_usage(run_id, summary)
        except Suspended:
            # 挂起是正常控制流：run 停在 waiting_approval，等 approve() 写信号后 resume。
            return self._with_usage(run_id, summarize(self.ledger.state(run_id)))
        except WorkerCrash:
            # 模拟崩溃：不改状态，进程"死"在这里，由调用方重开进程后 execute。
            raise
        except InvariantError:
            # 账本已被别的执行体写坏/写重复：不要把它伪装成业务失败。
            raise
        except Exception as exc:  # noqa: BLE001 - 顶层必须兜底成 run.failed
            record_once(
                self.ledger,
                run_id,
                EventType.RUN_FAILED,
                {"error": f"{type(exc).__name__}: {exc}"[:2000], "step_id": ""},
            )
            return self._with_usage(run_id, summarize(self.ledger.state(run_id)))

    def _with_usage(self, run_id: str, summary: dict[str, Any]) -> dict[str, Any]:
        """把规划阶段记录的 token 用量补进摘要，方便 CLI/宿主展示成本。"""
        for event in reversed(self.ledger.read(run_id)):
            if event.type == EventType.PLAN_READY:
                usage = (event.payload or {}).get("usage")
                if isinstance(usage, dict) and usage:
                    summary["usage"] = dict(usage)
                    cost = estimate_cost(summary["usage"])
                    if cost is not None:
                        summary["cost_usd"] = cost
                break
        return summary

    def cancel(self, run_id: str, *, by: str = "user", reason: str = "用户取消") -> dict[str, Any]:
        """显式取消一个未完成的 run。

        取消是终态；重复取消返回当前摘要而不是报错，方便宿主重试。已经完成的 run
        不会被改写（返回原状态），避免"取消已成功任务"的歧义。
        """
        if not reason.strip():
            raise ValueError("取消原因不能为空")
        state = self.ledger.state(run_id)
        if state.event_count == 0:
            raise KeyError(f"run 不存在：{run_id}")
        if state.is_terminal:
            return self._with_usage(run_id, summarize(state))
        record_once(
            self.ledger,
            run_id,
            EventType.RUN_CANCELLED,
            {"reason": reason.strip(), "by": str(by)[:120]},
            match={"reason": reason.strip()},
            actor="runtime",
        )
        return self._with_usage(run_id, summarize(self.ledger.state(run_id)))

    async def resume(self, run_id: str) -> dict[str, Any]:
        """恢复入口。与 execute 同义，单独命名是为了让调用点表达意图。"""
        return await self.execute(run_id)

    def _memory_prompt(self, org_id: str, user_id: str) -> str:
        """把该用户的长期记忆渲染成规划提示块；未配置记忆时返回空串。"""
        if self.memory is None:
            return ""
        return self.memory.format_for_prompt(org_id, user_id, limit=5)

    def _skills_prompt(self, task: str) -> str:
        """按任务召回技能包并渲染成提示块；未配置技能库时返回空串。"""
        if self.skills is None:
            return ""
        return self.skills.prompt_block(task)

    async def _remember_episode(
        self,
        ctx: LocalDurableContext,
        request: RunRequest,
        summary: Mapping[str, Any],
    ) -> None:
        """在 durable 步骤里沉淀情节记忆，保证崩溃重放不会重复写入。"""
        if self.memory is None:
            return
        steps_done = sum(1 for status in summary.get("steps", {}).values() if status == "done")
        text = (
            f"任务：{request.task[:200]}\n"
            f"结果：{steps_done} 个步骤完成，{summary.get('tool_calls', 0)} 次工具调用。"
        )
        await ctx.run(
            "memory:episode",
            self.memory.remember_episode,
            request.org_id,
            request.user_id,
            request.run_id,
            text,
        )

    async def run(
        self,
        task: str,
        *,
        user_id: str,
        org_id: str,
        run_id: str | None = None,
    ) -> dict[str, Any]:
        """提交并执行（评测与 CLI 的常用组合）。"""
        rid = self.submit(task, user_id=user_id, org_id=org_id, run_id=run_id)
        return await self.execute(rid)

    # ---- 审批 ---------------------------------------------------------------

    async def approve(
        self,
        run_id: str,
        step_id: str,
        *,
        decision: str,
        by: User,
        note: str = "",
    ) -> dict[str, Any]:
        """人工审批：校验身份与组织 → 写 durable 信号 → 立即恢复执行。

        校验放在写信号之前：信号一旦写入就是"已批准"的事实，不能事后撤回。
        """
        if decision not in ("approved", "rejected"):
            raise ValueError(f"decision 只能是 approved/rejected，收到 {decision!r}")
        state = self.ledger.state(run_id)
        if state.event_count == 0:
            raise KeyError(f"run 不存在：{run_id}")
        if state.status != STATUS_WAITING_APPROVAL:
            raise ValueError(f"run 当前状态为 {state.status}，没有待审批的步骤")
        pending = state.pending_approval
        if pending is None or pending != step_id:
            raise ValueError(f"步骤 {step_id} 没有待审批请求")
        if self.registry is not None:
            self.registry.require_same_org(by, state.org_id)
            if not self.registry.can_approve(by):
                raise PermissionError(f"{by.id} 角色 {by.role} 无权审批")
        self._write_signal(
            run_id,
            APPROVAL_SIGNAL.format(step_id=step_id),
            {"decision": decision, "by": by.id, "note": note},
        )
        return await self.execute(run_id)

    # ---- 内部 ---------------------------------------------------------------

    def _check_tenant_envelope(self, user: User) -> None:
        """提交前校验用户/组织/每日 run 数，避免信封只写在文档里。"""
        envelope = self.config.envelope
        rows = self.db.query("SELECT COUNT(DISTINCT user_id) AS u, COUNT(DISTINCT org_id) AS o FROM runs")
        users = int(rows[0]["u"]) if rows else 0
        orgs = int(rows[0]["o"]) if rows else 0
        user_exists = bool(self.db.query("SELECT 1 FROM runs WHERE user_id = ? LIMIT 1", (user.id,)))
        org_exists = bool(self.db.query("SELECT 1 FROM runs WHERE org_id = ? LIMIT 1", (user.org_id,)))
        envelope.check_new_tenant(
            users=users, orgs=orgs, user_exists=user_exists, org_exists=org_exists
        )
        day_start = datetime.now(UTC).strftime("%Y-%m-%dT00:00:00.000Z")
        today = self.db.query("SELECT COUNT(*) AS n FROM runs WHERE created_at >= ?", (day_start,))
        envelope.check_runs_per_day(int(today[0]["n"]) if today else 0)

    def _authenticate(self, user_id: str, org_id: str) -> User:
        """没有注册表时按"单用户开发模式"放行；有注册表时严格认证。"""
        if self.registry is None:
            return User(id=user_id or "local", org_id=org_id or self.config.org_id)
        user = self.registry.get(user_id)
        if user is None:
            raise PermissionError(f"未注册用户：{user_id}")
        self.registry.require_same_org(user, org_id)
        return user

    def _gateway_for(self, user: User) -> Gateway:
        if self.registry is None:
            return self.gateway
        allowed = self.registry.allowed_tools(user, available=self.gateway.tools)
        self.config.envelope.check_tools(len(allowed))
        if self.gateway_factory is not None:
            return self.gateway_factory(allowed, user)
        return Gateway(
            self.gateway.tools,
            allowed=allowed,
            user_id=user.id,
            org_id=user.org_id,
            side_effects=self.gateway.side_effects,
            timeout_s=self.gateway.timeout_s,
        )

    def _write_signal(self, run_id: str, name: str, payload: Mapping[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        with self.db.tx() as cur:
            cur.execute(
                "INSERT OR REPLACE INTO signals (run_id, name, payload, created_at, consumed_at)"
                " VALUES (?, ?, ?, ?, NULL)",
                (run_id, name, body, time.time()),
            )


class _StateAccessor:
    """``runtime.state(run_id)`` 之类的顺手语法，避免每个调用点都 import state。"""

    def __init__(self, ledger: Ledger) -> None:
        self.ledger = ledger

    def __call__(self, run_id: str) -> RunState:
        return self.ledger.state(run_id)

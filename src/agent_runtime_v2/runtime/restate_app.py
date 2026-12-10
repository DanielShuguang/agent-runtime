"""R4：Restate 适配层。

这一层只做三件事：

* 把 ``workflows.run_agent`` 需要的鸭子类型上下文（``run`` / ``promise``）
  映射到 Restate SDK 1.6.0 的 durable ``Context``；
* 提供不联网、不依赖 SMTP 的默认依赖装配（SQLite ledger + 内建工具）；
* 把 ``run_agent`` 注册成一个 Restate ``Workflow``，并导出 ASGI ``app``。

设计边界：业务状态机仍然只有 ``workflows.run_agent`` 一份实现。Restate 与本地
内核（B 方案）共用同一个状态机、同一份 ledger 投影；差异只在“durable 执行”
由谁提供——Restate journal 或 SQLite journal。
"""

from __future__ import annotations

import inspect
import json
from collections.abc import Callable, Mapping
from datetime import timedelta
from typing import Any

from ..audit.db import Database
from ..audit.ledger import SqliteLedger
from ..audit.side_effects import SideEffectStore
from ..config import Config
from ..tools.builtin import BUILTIN_TOOLS
from ..tools.gateway import Gateway
from .planner import ScriptedPlanner
from .workflows import RunRequest, RuntimeDeps, run_agent

try:  # Restate 是可选依赖；未安装时本模块仍然可以导入，便于契约测试。
    import restate
    from restate import TerminalError, Workflow, select
except ImportError:  # pragma: no cover - 只在未安装 restate 时走到
    restate = None  # type: ignore[assignment]
    TerminalError = None  # type: ignore[assignment,misc]
    Workflow = None  # type: ignore[assignment,misc]
    select = None  # type: ignore[assignment]

__all__ = [
    "AgentRun",
    "RestateDurableContext",
    "agent_run",
    "app",
    "build_deps",
    "endpoint",
    "run_agent_restate",
]


def _jsonable(value: Any) -> Any:
    """把 action 返回值归一化成可写入 Restate journal 的 JSON 值。

    ``record_once`` 返回的是 ``Event`` 数据类；Restate 的 ``DefaultSerde`` 在
    没有返回类型提示时直接 ``json.dumps``，无法序列化 ``Event``。这里采用与
    ``LocalDurableContext`` journal 完全相同的归一化（``default=str``），让同一
    个 action 在两种内核下写出的值语义一致。调用方目前都忽略这些返回值；
    ``plan`` / 工具结果本身是 JSON 兼容的 dict，会被原样保留。
    """

    return json.loads(json.dumps(value, ensure_ascii=False, sort_keys=True, default=str))


class RestateDurableContext:
    """把 ``restate.Context`` 适配成 ``workflows`` 需要的 duck-typed 上下文。

    ``workflows`` 只要求两个方法：

    * ``await ctx.run(name, fn, *args, **kwargs)``：把副作用记入 journal，重放时
      直接返回旧结果；
    * ``await ctx.promise(name, timeout_s=None)``：等待外部 signal，超时抛
      ``TimeoutError``。

    Restate SDK 的 ``Context.run`` 是同步方法且只接受位置参数元组，因此这里把
    任意 ``*args/**kwargs`` 收进闭包，并把协程函数包成 ``async def`` action（SDK
    会直接 await；同步函数仍交给 SDK 的 executor 执行）。
    """

    def __init__(self, ctx: Any) -> None:
        self.ctx = ctx

    async def run(
        self,
        name: str,
        fn: Callable[..., Any],
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        """在 Restate journal 中至多执行一次 ``fn``；重放时返回 journal 值。"""

        if not callable(fn):
            raise TypeError(f"ctx.run 的 action 必须是可调用对象，收到 {type(fn).__name__}")

        if inspect.iscoroutinefunction(fn):
            async def action() -> Any:
                return _jsonable(await fn(*args, **kwargs))

        else:
            def action() -> Any:
                result = fn(*args, **kwargs)
                if inspect.isawaitable(result):
                    raise TypeError(
                        "ctx.run 收到同步函数返回 awaitable；请直接传入协程函数，"
                        "不要用 lambda 包裹 async 函数"
                    )
                return _jsonable(result)

        return await self.ctx.run(name, action)

    async def promise(self, name: str, timeout_s: float | None = None) -> Any:
        """等待 durable promise；有超时则同时等待 durable sleep。

        Restate 的 promise 由外部 signal 唤醒（见 ``AgentRun.approve``）。超时
        必须使用同一上下文里的 durable timer：``select`` 只接受
        ``ServerDurableFuture``，所以传 ``promise.value()`` 而不是 promise 本身。
        """

        promise = self.ctx.promise(name)
        if timeout_s is None:
            return await promise.value()

        seconds = float(timeout_s)
        if seconds < 0:
            raise ValueError(f"timeout_s 不能为负数：{timeout_s}")

        key, value = await select(
            signal=promise.value(),
            timeout=self.ctx.sleep(timedelta(seconds=seconds)),
        )
        if key == "timeout":
            raise TimeoutError(f"durable promise {name!r} 在 {seconds:g} 秒后超时")
        return value


def build_deps(
    config: Config | None = None,
    db_path: str | None = None,
    *,
    planner: Any = None,
    registry: Any = None,
) -> RuntimeDeps:
    """装配默认依赖：SQLite ledger + 内建工具 + 脚本规划器。

    ``db_path`` 可以是 ``sqlite:///`` URL，也可以是普通文件路径；为空时使用
    ``config.database_url``。不注册 SMTP、不发起网络请求；``send_email`` 在没有
    SMTP 配置时只会写本地 outbox（与本地内核一致）。
    """

    cfg = config or Config.from_env()
    database = Database(db_path or cfg.database_url)
    ledger = SqliteLedger(database)

    gateway = Gateway(side_effects=SideEffectStore(database))
    for spec in BUILTIN_TOOLS.values():
        gateway.register(spec)
    # Gateway 默认 allowed 为空；单机/自托管场景放开全部已注册的内建工具。
    gateway.allowed = frozenset(gateway.tools)

    return RuntimeDeps(
        ledger=ledger,
        gateway=gateway,
        planner=planner if planner is not None else ScriptedPlanner(),
        approval_timeout_s=float(cfg.approval_timeout_s),
        registry=registry,
        config=cfg,
    )


async def run_agent_restate(ctx: Any, req: RunRequest, deps: RuntimeDeps) -> dict[str, Any]:
    """在 Restate 上下文中运行唯一的状态机 ``workflows.run_agent``。

    允许传入原始 ``restate.Context`` 或已经包好的 ``RestateDurableContext``，
    便于测试和组合。
    """

    adapter = ctx if isinstance(ctx, RestateDurableContext) else RestateDurableContext(ctx)
    return await run_agent(adapter, req, deps)


if restate is not None:

    class AgentRun(Workflow):
        """Restate Workflow：``run`` 主 handler + ``approve`` 审批 signal。"""

        def __init__(self, config: Config | None = None, *, deps: RuntimeDeps | None = None) -> None:
            super().__init__("AgentRun")
            self._config = config or Config.from_env()
            self._deps = deps
            # Restate 1.6.0 的绑定方式：在实例上把 Workflow 装饰器应用到方法。
            self.run = self.main()(self.run)  # type: ignore[method-assign]
            self.approve = self.handler()(self.approve)  # type: ignore[method-assign]

        def dependencies(self) -> RuntimeDeps:
            """惰性装配依赖，避免仅导入模块就创建数据库连接。"""

            if self._deps is None:
                self._deps = build_deps(self._config)
            return self._deps

        async def run(  # type: ignore[override]
            self, ctx: Any, req: dict[str, Any]
        ) -> dict[str, Any]:
            if not isinstance(req, Mapping):
                raise TerminalError("run 请求必须是 JSON object")

            run_id = str(req.get("run_id") or "").strip()
            task = str(req.get("task") or "").strip()
            if not run_id or not task:
                raise TerminalError("run 请求缺少非空的 run_id 或 task")

            # Restate 以 workflow key 隔离 promise；run_id 必须与 key 一致，否则
            # approve 会解析到另一个 key 下的 promise。
            key_fn = getattr(ctx, "key", None)
            if callable(key_fn):
                key = str(key_fn() or "").strip()
                if key and key != run_id:
                    raise TerminalError(
                        f"run_id {run_id!r} 与 Restate workflow key {key!r} 不一致"
                    )

            request = RunRequest(
                run_id=run_id,
                task=task,
                user_id=str(req.get("user_id") or "restate"),
                org_id=str(req.get("org_id") or self._config.org_id),
            )
            return await run_agent_restate(ctx, request, self.dependencies())

        async def approve(  # type: ignore[override]
            self, ctx: Any, payload: dict[str, Any]
        ) -> dict[str, Any]:
            """把审批结果解析为 ``approve:<step_id>`` durable promise。

            由 ``restate`` 以 workflow key 路由到同一个 AgentRun 实例；promise
            在 ``run_agent`` 的审批处等待，从而实现“人审挂起、signal 唤醒”。
            """

            if not isinstance(payload, Mapping):
                raise TerminalError("approve 请求必须是 JSON object")

            step_id = str(payload.get("step_id") or "").strip()
            decision = str(payload.get("decision") or "approved").strip()
            if not step_id:
                raise TerminalError("approve 请求缺少 step_id")
            if decision not in {"approved", "rejected"}:
                raise TerminalError(f"approve decision 只能是 approved/rejected：{decision!r}")

            signal_name = f"approve:{step_id}"
            promise = ctx.promise(signal_name)
            await promise.resolve(dict(payload))
            return {"step_id": step_id, "decision": decision, "signal": signal_name}


    agent_run = AgentRun()
    app = restate.app([agent_run])
    # 同时导出 ``endpoint``，方便不同部署脚本按习惯引用。
    endpoint = app
else:  # pragma: no cover - 未安装 restate 时
    AgentRun = None  # type: ignore[assignment,misc]
    agent_run = None
    app = None
    endpoint = None

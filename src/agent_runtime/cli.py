"""命令行入口：用户管理、本地运行、审批、审计检查与离线评测。

**本文件不 import restate**——保证在没装 Restate 的机器上也能跑 ``doctor`` / ``plan`` /
``ledger-demo``；``run`` / ``approve`` 走进程内 ``LocalRuntime``（不连 Restate 服务）。

所有子命令的 ``--help`` 均为中文。用户文件解析顺序：
``--users-file`` > 环境变量 ``ARV_USERS_FILE`` > ``.data/users.json``。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import secrets
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from .audit.db import Database
from .audit.ledger import InMemoryLedger, SqliteLedger
from .audit.side_effects import SideEffectStore
from .config import Config, Envelope, dotenv_file, load_dotenv, sqlite_path
from .domain.events import EventType
from .eval.datasets import ALL_TASKS
from .eval.local_adapter import LocalHarnessAdapter, offline_tool_specs
from .eval.runner import compare, summarize, to_markdown
from .llm import LLMCallError, LLMConfigError, build_llm, load_llm_config, redact
from .memory.store import SqliteMemoryStore
from .runtime.local import LocalRuntime, RuntimeOptions
from .runtime.planner import LLMPlanner, PlanRejected, ScriptedPlanner
from .runtime.skills import SkillLibrary, default_skills_dir, load_skill_dir
from .tools.builtin import BUILTIN_TOOLS
from .tools.gateway import Gateway, call_key
from .tools.permissions import Role, User, UserRegistry

DEFAULT_DB = ".data/audit.db"
DEFAULT_USERS_FILE = ".data/users.json"


# ---------------------------------------------------------------- 公共小工具


def _err(message: str) -> None:
    print(f"错误：{message}", file=sys.stderr)


def _db_url(value: str | None) -> str:
    """解析 ``--db``：显式参数 > ``ARV_DATABASE_URL`` > 默认库。

    注意不能把默认库写进 argparse 的 ``default``——那会让环境变量永远被默认值覆盖，
    出现 doctor 显示 A 库、run 写 B 库的错位。
    """
    if value is None:
        value = os.environ.get("ARV_DATABASE_URL") or DEFAULT_DB
    if value.startswith("sqlite:") or "://" in value:
        return value
    return f"sqlite:///{value}"


def _users_path(args: argparse.Namespace) -> Path:
    explicit = getattr(args, "users_file", None)
    if explicit:
        return Path(explicit)
    from_env = os.getenv("ARV_USERS_FILE")
    if from_env:
        return Path(from_env)
    return Path(DEFAULT_USERS_FILE)


def _load_registry(path: Path) -> UserRegistry | None:
    if not path.exists():
        _err(f"用户文件不存在：{path}（先运行 agent-runtime useradd 创建用户）")
        return None
    try:
        return UserRegistry.load(path)
    except ValueError as exc:
        _err(str(exc))
        return None


def _open_runtime(
    *,
    db_url: str,
    registry: UserRegistry,
    planner: ScriptedPlanner,
) -> LocalRuntime:
    config = Config.from_env()
    config.database_url = db_url
    db = Database(db_url)
    store = SideEffectStore(db)
    gateway = Gateway(
        BUILTIN_TOOLS,
        allowed=frozenset(BUILTIN_TOOLS),
        side_effects=store,
        timeout_s=config.step_timeout_s,
    )
    skills_dir = default_skills_dir()
    skills = SkillLibrary(load_skill_dir(skills_dir)) if skills_dir.is_dir() else SkillLibrary({})
    return LocalRuntime(
        db,
        planner=planner,
        gateway=gateway,
        registry=registry,
        config=config,
        options=RuntimeOptions(
            approval_timeout_s=config.approval_timeout_s,
            tool_timeout_s=config.step_timeout_s,
        ),
        side_effects=store,
        memory=SqliteMemoryStore(db),
        skills=skills,
    )


def _state_payload(state: Any) -> dict[str, Any]:
    """把 RunState 变成 CLI 可 JSON 化的摘要（不塞完整工具结果，避免输出过大）。"""
    return {
        "run_id": state.run_id,
        "task": state.task,
        "user_id": state.user_id,
        "org_id": state.org_id,
        "status": state.status,
        "fence": state.fence,
        "event_count": state.event_count,
        "tool_calls": state.tool_calls,
        "pending_approval": state.pending_approval,
        "budget_exceeded": state.budget_exceeded,
        "steps": {
            step_id: {
                "kind": step.kind,
                "tool": step.tool,
                "status": step.status,
                "attempts": step.attempts,
                "requires_approval": step.requires_approval,
                "call_key": step.call_key,
                "error": step.error,
            }
            for step_id, step in sorted(state.steps.items())
        },
        "approvals": {
            step_id: {
                "step_id": approval.step_id,
                "action": approval.action,
                "risk": approval.risk,
                "requested_by": approval.requested_by,
                "decision": approval.decision,
                "resolved_by": approval.resolved_by,
                "note": approval.note,
            }
            for step_id, approval in sorted(state.approvals.items())
        },
    }


# ---------------------------------------------------------------- 原有子命令


def cmd_doctor(args: argparse.Namespace) -> int:
    """打印环境、配置来源与边界信封，用于开工前确认这台机器能不能跑。"""
    env = Envelope()
    try:
        cfg = Config.from_env()
    except ValueError as exc:
        _err(f"配置不合法：{exc}")
        return 1
    print("== env ==")
    print(f"python      : {platform.python_version()} ({sys.executable})")
    print(f"platform    : {platform.system()} {platform.release()} ({platform.machine()})")
    print(f"config      : {dotenv_file() if dotenv_file() else '环境变量 / 默认值'}")
    print(f"database    : {cfg.database_url}")
    db_file = sqlite_path(cfg.database_url)
    if db_file is not None:
        try:
            db_file.parent.mkdir(parents=True, exist_ok=True)
            print(f"db dir      : {db_file.parent.resolve()}（可写）")
        except OSError as exc:
            print(f"db dir      : {db_file.parent}（不可写：{exc}）")
    print(f"restate     : {cfg.restate_url}  (admin {cfg.restate_admin_url})")
    if getattr(args, "check_restate", False):
        import urllib.request

        health = cfg.restate_admin_url.rstrip("/") + "/health"
        try:
            with urllib.request.urlopen(health, timeout=1.5) as response:
                print(f"restate ping: HTTP {response.status}")
        except Exception as exc:  # noqa: BLE001 - 探测失败不是错误，给提示即可
            print(f"restate ping: 未连通（{exc.__class__.__name__}）；本地内核不依赖 Restate")
    print()
    print("== envelope ==")
    for name, value in env.as_dict().items():
        print(f"  {name:<22} {value}")
    print()
    print("== tools ==")
    for spec in BUILTIN_TOOLS.values():
        side = "副作用" if spec.side_effect else "-"
        print(f"  {spec.name:<14} required={spec.required} {side}")
    print()
    print("提示：工具必须经 Gateway 调用（权限 + 幂等 + 审计）；直接调用属于绕过控制面。")
    return 0


#: ``agent-runtime init`` 生成的 .env 模板：只放本地开发默认值，不含任何密钥。
ENV_TEMPLATE = """# Agent Runtime 本地配置（由 `agent-runtime init` 生成；不要提交到仓库）
# 真实环境变量优先于本文件；修改后无需重启，下一次命令自动生效。
ARV_DATABASE_URL=sqlite:///./.data/audit.db
ARV_ORG_ID=default
ARV_RESTATE_URL=http://localhost:8080
ARV_RESTATE_ADMIN_URL=http://localhost:9070
ARV_STEP_TIMEOUT_S=300
ARV_APPROVAL_TIMEOUT_S=86400

# 用户与会话
ARV_USERS_FILE=.data/users.json

# 通过 SMTP 真发邮件时才需要（默认写 .data/outbox）
# ARV_SMTP_HOST=smtp.example.com
# ARV_SMTP_PORT=465
# ARV_SMTP_USER=
# ARV_SMTP_PASSWORD=

# 模型配置（可选）：填好后用 `agent-runtime plan --llm-config config/llm.toml`
# ARV_LLM_CONFIG=config/llm.toml
"""


def cmd_init(args: argparse.Namespace) -> int:
    """初始化本地目录与配置：幂等、跨平台，不覆盖已有文件（除非 --force）。"""
    root = Path.cwd()
    (root / ".data").mkdir(parents=True, exist_ok=True)
    env_path = root / ".env"
    if env_path.exists() and not args.force:
        print(f"已存在 {env_path}，跳过（需要覆盖请加 --force）")
    else:
        env_path.write_text(ENV_TEMPLATE, encoding="utf-8")
        print(f"已写入 {env_path}")

    example = root / "config" / "llm.example.toml"
    target = root / "config" / "llm.toml"
    if example.is_file() and (args.force or not target.exists()):
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(example, target)
        print(f"已生成 {target}（填入 api_key 后可用）")
    elif target.exists():
        print(f"已存在 {target}，跳过")

    python = ".venv\\Scripts\\python.exe" if os.name == "nt" else ".venv/bin/python"
    print()
    print("下一步：")
    print(f"  {python} -m pip install -e \".[dev]\"")
    print(f"  {python} -m agent_runtime.cli doctor --check-restate")
    return 0


def _planner_from_args(args: argparse.Namespace) -> Any:
    """按 ``--llm-config`` 选择真模型规划器，否则用确定性计划器。

    模型配置缺失/占位符/接口不可达时抛 :class:`LLMConfigError` 或
    :class:`LLMCallError`，由调用方转成中文错误与退出码 1。
    """
    config_path = getattr(args, "llm_config", None) or os.environ.get("ARV_LLM_CONFIG")
    if not config_path:
        return ScriptedPlanner(with_approval=getattr(args, "approval", False))
    config = load_llm_config(config_path)
    print(f"使用模型：{config.model}（{config.base_url}，密钥 {redact(config)['api_key']}）")
    return LLMPlanner(
        config.model,
        temperature=config.temperature,
        llm=build_llm(config),
        tools=tuple(BUILTIN_TOOLS),
    )


def _print_usage(planner: Any) -> None:
    """在 plan/run 输出后追加 token 用量；规划器不返回用量时保持安静。"""
    usage = getattr(planner, "last_usage", None)
    if usage:
        print(f"\n== token 用量 ==\n{json.dumps(usage, ensure_ascii=False)}")


def cmd_plan(args: argparse.Namespace) -> int:
    """生成计划并打印 JSON；``--llm-config`` 时走真模型，否则用确定性计划器。"""
    try:
        planner = _planner_from_args(args)
        plan = planner.plan(args.task)
    except LLMConfigError as exc:
        _err(f"LLM 配置不可用：{exc}")
        return 1
    except LLMCallError as exc:
        _err(f"模型调用失败：{exc}")
        return 1
    except PlanRejected as exc:
        _err(f"模型没有产出合法计划：{exc}")
        return 1
    print(json.dumps(plan.as_dict(), ensure_ascii=False, indent=2))
    _print_usage(planner)
    if args.keys:
        print("\n== 幂等键预览（纯函数，重放时一致）==")
        for step in plan.steps:
            if step.kind == "tool" and step.tool:
                key = call_key("run_demo", step.step_id, step.tool, step.args)
                print(f"  {step.step_id} {step.tool:<12} {key}")
    return 0


def cmd_llm_check(args: argparse.Namespace) -> int:
    """只发一次最小 chat 请求，确认配置里的密钥、地址、模型名都能用。"""
    try:
        config = load_llm_config(args.config)
    except LLMConfigError as exc:
        _err(str(exc))
        return 1
    print("== LLM 配置（密钥已脱敏） ==")
    print(json.dumps(redact(config), ensure_ascii=False, indent=2))
    started = time.perf_counter()
    try:
        text = build_llm(config)(args.prompt)
    except LLMCallError as exc:
        _err(f"连通性检查失败：{exc}")
        return 1
    elapsed = time.perf_counter() - started
    print(f"== 模型回复（{elapsed:.2f}s） ==")
    print(text.strip())
    return 0


def cmd_ledger_demo(args: argparse.Namespace) -> int:
    """在内存账本上走一遍最小生命周期，验证哈希链与投影。"""
    ledger = InMemoryLedger()
    run_id = "run_demo"
    ledger.append(run_id, EventType.RUN_CREATED, {"task": args.task, "org_id": "org_1", "user_id": "u_1"})
    ledger.append(run_id, EventType.RUN_CLAIMED, {"fence": 1, "owner": "worker-a"})
    plan = ScriptedPlanner().plan(args.task)
    # 注意：payload["plan"] 必须是步骤列表（折叠器按 step_id 逐条建）、不是 Plan 的包装字典
    ledger.append(run_id, EventType.PLAN_READY, {"plan": plan.as_dict()["steps"]})
    ledger.append(run_id, EventType.STEP_STARTED, {"step_id": "s1"})
    ledger.append(run_id, EventType.TOOL_INTENT, {"step_id": "s1", "call_key": "call_demo", "tool": "web_search"})
    ledger.append(run_id, EventType.TOOL_RESULT, {"step_id": "s1", "call_key": "call_demo", "result": {"items": []}})
    ledger.append(run_id, EventType.STEP_COMPLETED, {"step_id": "s1", "result": {"items": []}})
    ledger.append(run_id, EventType.RUN_COMPLETED, {"steps_total": 1})

    print("== events ==")
    for event in ledger.read(run_id):
        print(f"  #{event.seq:<2} {event.type:<22} {event.digest[:20]}...")
    ledger.verify_chain(run_id)
    state = ledger.state(run_id)
    print()
    print(f"哈希链校验：通过（{len(ledger.read(run_id))} 条）")
    print(f"投影状态  ：{state.status}  已完成步骤={sorted(s for s, st in state.steps.items() if st.status == 'done')}")
    return 0


# ---------------------------------------------------------------- 用户与运行


def cmd_useradd(args: argparse.Namespace) -> int:
    """创建用户并打印只显示一次的明文令牌（文件里只存 sha256）。"""
    path = _users_path(args)
    try:
        registry = UserRegistry.load(path) if path.exists() else UserRegistry()
    except ValueError as exc:
        _err(str(exc))
        return 1
    user_id = args.user_id or f"user_{secrets.token_hex(3)}"
    user = User(
        id=user_id,
        org_id=args.org,
        role=Role(args.role),
        display_name=args.name,
    )
    try:
        token = registry.add_user(user)
        registry.save(path)
    except (ValueError, OSError) as exc:
        _err(str(exc))
        return 1
    print(f"username: {user_id}")
    print(f"token: {token}")
    print("注意：token 只显示这一次，请立即妥善保存；文件里保存的是 sha256 摘要。")
    return 0


def _restore_env(name: str, previous: str | None) -> None:
    if previous is None:
        os.environ.pop(name, None)
    else:
        os.environ[name] = previous


def cmd_run(args: argparse.Namespace) -> int:
    """用令牌认证后，在本进程内执行一次 LocalRuntime 运行。"""
    path = _users_path(args)
    registry = _load_registry(path)
    if registry is None:
        return 1
    user = registry.authenticate(args.token)
    if user is None:
        _err("令牌无效或用户不存在")
        return 1
    if args.user_id and args.user_id != user.id:
        _err(f"令牌属于 {user.id}，不能冒充 {args.user_id}")
        return 1
    if args.org and args.org != user.org_id:
        _err(f"{user.id} 无权访问 org={args.org}")
        return 1

    previous_outbox = os.environ.get("ARV_OUTBOX_DIR")
    if args.outbox:
        os.environ["ARV_OUTBOX_DIR"] = str(Path(args.outbox).resolve())
    runtime: LocalRuntime | None = None
    try:
        planner = _planner_from_args(args)
        runtime = _open_runtime(
            db_url=_db_url(args.db),
            registry=registry,
            planner=planner,
        )
        summary = asyncio.run(runtime.run(args.task, user_id=user.id, org_id=user.org_id))
        state = runtime.get_state(summary["run_id"])
    except (LLMConfigError, LLMCallError, PlanRejected) as exc:
        _err(f"模型不可用：{exc}")
        return 1
    except Exception as exc:  # noqa: BLE001 - CLI 边界统一转成中文错误与退出码
        _err(f"运行失败：{exc}")
        return 1
    finally:
        if runtime is not None:
            runtime.close()
        _restore_env("ARV_OUTBOX_DIR", previous_outbox)

    print(json.dumps(summary, ensure_ascii=False, indent=2))
    usage = summary.get("usage")
    if usage:
        print(f"\n== token 用量 ==\n{json.dumps(usage, ensure_ascii=False)}")
    status = summary.get("status")
    if status == "completed":
        return 0
    if status == "waiting_approval":
        pending = state.pending_approval or "<step>"
        # 提示要能直接复制执行：非默认用户文件、数据库都要带上，否则照抄会读错库/用户。
        hint = (
            f"agent-runtime approve {summary['run_id']} {pending} --approve --token <token>"
            f" --db {_db_url(args.db)}"
        )
        users_file = args.users_file or os.environ.get("ARV_USERS_FILE")
        if users_file:
            hint += f" --users-file {users_file}"
        print(
            f"提示：运行 {summary['run_id']} 等待审批，请执行：{hint}",
            file=sys.stderr,
        )
    return 2


def cmd_approve(args: argparse.Namespace) -> int:
    """以审批人身份批准或拒绝某一步，然后继续执行。"""
    path = _users_path(args)
    registry = _load_registry(path)
    if registry is None:
        return 1
    user = registry.authenticate(args.token)
    if user is None:
        _err("令牌无效或用户不存在")
        return 1
    runtime: LocalRuntime | None = None
    try:
        runtime = _open_runtime(
            db_url=_db_url(args.db),
            registry=registry,
            planner=ScriptedPlanner(with_approval=True),
        )
        summary = asyncio.run(
            runtime.approve(
                args.run_id,
                args.step_id,
                decision=args.decision,
                by=user,
                note=args.note,
            )
        )
    except (KeyError, ValueError, PermissionError, RuntimeError) as exc:
        message = exc.args[0] if isinstance(exc, KeyError) and exc.args else str(exc)
        _err(str(message))
        return 1
    finally:
        if runtime is not None:
            runtime.close()
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def cmd_cancel(args: argparse.Namespace) -> int:
    """取消一个未完成的 run；已完成/已取消的 run 原样返回。"""
    runtime: LocalRuntime | None = None
    try:
        runtime = _open_runtime(
            db_url=_db_url(args.db),
            registry=None,
            planner=ScriptedPlanner(),
        )
        summary = runtime.cancel(args.run_id, by="cli", reason=args.reason)
    except KeyError as exc:
        message = exc.args[0] if exc.args else str(exc)
        _err(str(message))
        return 1
    except (ValueError, PermissionError, RuntimeError) as exc:
        _err(str(exc))
        return 1
    finally:
        if runtime is not None:
            runtime.close()
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def cmd_inspect(args: argparse.Namespace) -> int:
    """查看运行投影状态；``--events`` 逐行打印事件摘要。"""
    db = Database(_db_url(args.db))
    try:
        ledger = SqliteLedger(db)
        state = ledger.state(args.run_id)
        if state.event_count == 0:
            _err(f"run 不存在：{args.run_id}")
            return 1
        if args.events:
            for event in ledger.read(args.run_id):
                print(f"{event.seq} {event.type} {event.actor}")
        else:
            print(json.dumps(_state_payload(state), ensure_ascii=False, indent=2))
    finally:
        db.close()
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    """校验哈希链完整性。"""
    db = Database(_db_url(args.db))
    try:
        ledger = SqliteLedger(db)
        state = ledger.state(args.run_id)
        if state.event_count == 0:
            _err(f"run 不存在：{args.run_id}")
            return 1
        try:
            ledger.verify_chain(args.run_id)
        except Exception as exc:  # noqa: BLE001 - 链损坏时报告原文并退出 1
            _err(f"链校验失败：{exc}")
            return 1
        print(f"链完整（共 {state.event_count} 条事件）")
    finally:
        db.close()
    return 0


# ---------------------------------------------------------------- 离线评测


def cmd_bench(args: argparse.Namespace) -> int:
    """对内置数据集跑本地实现（完全离线），输出 Markdown 报告。"""
    tasks = list(ALL_TASKS)
    if args.limit is not None:
        if args.limit < 1:
            _err("--limit 必须 >= 1")
            return 1
        tasks = tasks[: args.limit]
    with tempfile.TemporaryDirectory(prefix="agent-runtime-bench-") as tmp:
        adapter = LocalHarnessAdapter(
            planner=ScriptedPlanner(),
            tools=offline_tool_specs(Path(tmp) / "outbox"),
        )
        rows = asyncio.run(compare(tasks, [adapter], concurrency=4))
    markdown = to_markdown(summarize(rows))
    print(markdown)
    if args.out:
        Path(args.out).write_text(markdown + "\n", encoding="utf-8")
        print(f"报告已写入：{args.out}", file=sys.stderr)
    if args.json:
        Path(args.json).write_text(
            json.dumps(rows, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(f"明细已写入：{args.json}", file=sys.stderr)
    return 0


# ---------------------------------------------------------------- 参数解析


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agent-runtime", description="agent-runtime 命令行")
    sub = parser.add_subparsers(dest="command", required=True)

    init = sub.add_parser("init", help="初始化 .env、.data 与模型配置（跨平台、幂等）")
    init.add_argument("--force", action="store_true", help="覆盖已存在的 .env 与 config/llm.toml")
    init.set_defaults(func=cmd_init)

    doctor = sub.add_parser("doctor", help="环境与边界检查")
    doctor.add_argument("--check-restate", action="store_true", help="额外探测 Restate 管理端口健康")
    doctor.set_defaults(func=cmd_doctor)

    plan = sub.add_parser("plan", help="生成计划（默认确定性；可接真模型）")
    plan.add_argument("--task", default="调研 MCP 协议的现状", help="任务描述")
    plan.add_argument("--approval", action="store_true", help="让 send_email 步骤需要审批")
    plan.add_argument("--keys", action="store_true", help="同时预览每步的幂等键")
    plan.add_argument(
        "--llm-config",
        default=None,
        metavar="PATH",
        help="LLM 配置 TOML；给了就用真模型规划（默认不连模型）",
    )
    plan.set_defaults(func=cmd_plan)

    llm_check = sub.add_parser("llm-check", help="检查 LLM 配置与密钥连通性")
    llm_check.add_argument(
        "--config",
        default=None,
        metavar="PATH",
        help="配置路径（默认 config/llm.toml，可用 ARV_LLM_CONFIG 覆盖）",
    )
    llm_check.add_argument(
        "--prompt",
        default="这是一次连通性检查，请只回复两个字：可用",
        help="自检用的最小 prompt",
    )
    llm_check.set_defaults(func=cmd_llm_check)

    demo = sub.add_parser("ledger-demo", help="内存账本走一遍生命周期")
    demo.add_argument("--task", default="调研 MCP 协议的现状", help="任务描述")
    demo.set_defaults(func=cmd_ledger_demo)

    useradd = sub.add_parser("useradd", help="创建用户并打印一次性令牌")
    useradd.add_argument("--name", required=True, help="显示名（如 张三）")
    useradd.add_argument(
        "--role",
        default="operator",
        choices=["viewer", "operator", "admin"],
        help="角色：viewer 只读 / operator 可发邮件 / admin 全部工具",
    )
    useradd.add_argument("--org", default="default", help="组织 id（默认 default）")
    useradd.add_argument("--user-id", default=None, help="用户 id（默认自动生成 user_xxxxxx）")
    useradd.add_argument("--db", default=None, help="审计数据库路径或 URL（默认 ARV_DATABASE_URL 或 .data/audit.db）")
    useradd.add_argument(
        "--users-file",
        default=None,
        help="用户文件（默认 .data/users.json；也可用 ARV_USERS_FILE 指定）",
    )
    useradd.set_defaults(func=cmd_useradd)

    run = sub.add_parser("run", help="认证后执行一次本地运行")
    run.add_argument("task", help="任务描述")
    run.add_argument("--token", required=True, help="useradd 输出的明文令牌")
    run.add_argument("--user-id", default=None, help="校验令牌所属用户（可选）")
    run.add_argument("--org", default=None, help="校验组织归属（可选）")
    run.add_argument("--db", default=None, help="审计数据库路径或 URL（默认 ARV_DATABASE_URL 或 .data/audit.db）")
    run.add_argument(
        "--users-file",
        default=None,
        help="用户文件（默认 .data/users.json；也可用 ARV_USERS_FILE 指定）",
    )
    run.add_argument("--outbox", default=None, help="发信 outbox 目录（覆盖 ARV_OUTBOX_DIR）")
    run.add_argument("--approval", action="store_true", help="让 send_email 步骤先请求审批")
    run.add_argument(
        "--llm-config",
        default=None,
        metavar="PATH",
        help="LLM 配置 TOML；给了就用真模型规划（默认用确定性计划器）",
    )
    run.set_defaults(func=cmd_run)

    approve = sub.add_parser("approve", help="批准或拒绝等待中的步骤")
    approve.add_argument("run_id", help="运行 id")
    approve.add_argument("step_id", help="等待审批的步骤 id")
    decision = approve.add_mutually_exclusive_group(required=True)
    decision.add_argument(
        "--approve", dest="decision", action="store_const", const="approved", help="批准"
    )
    decision.add_argument(
        "--reject", dest="decision", action="store_const", const="rejected", help="拒绝"
    )
    approve.add_argument("--token", required=True, help="审批人的明文令牌")
    approve.add_argument("--note", default="", help="审批备注")
    approve.add_argument("--db", default=None, help="审计数据库路径或 URL（默认 ARV_DATABASE_URL 或 .data/audit.db）")
    approve.add_argument(
        "--users-file",
        default=None,
        help="用户文件（默认 .data/users.json；也可用 ARV_USERS_FILE 指定）",
    )
    approve.set_defaults(func=cmd_approve)

    cancel = sub.add_parser("cancel", help="取消一个未完成的运行")
    cancel.add_argument("run_id", help="运行 id")
    cancel.add_argument("--reason", default="用户取消", help="取消原因（写入审计事件）")
    cancel.add_argument(
        "--db", default=None, help="审计数据库路径或 URL（默认 ARV_DATABASE_URL 或 .data/audit.db）"
    )
    cancel.set_defaults(func=cmd_cancel)

    inspect = sub.add_parser("inspect", help="查看运行状态与事件")
    inspect.add_argument("run_id", help="运行 id")
    inspect.add_argument("--events", action="store_true", help="逐行打印事件：seq type actor")
    inspect.add_argument("--db", default=None, help="审计数据库路径或 URL（默认 ARV_DATABASE_URL 或 .data/audit.db）")
    inspect.add_argument(
        "--users-file",
        default=None,
        help="用户文件（保留参数，读取审计状态本身不需要认证）",
    )
    inspect.set_defaults(func=cmd_inspect)

    verify = sub.add_parser("verify", help="校验哈希链完整性")
    verify.add_argument("run_id", help="运行 id")
    verify.add_argument("--db", default=None, help="审计数据库路径或 URL（默认 ARV_DATABASE_URL 或 .data/audit.db）")
    verify.set_defaults(func=cmd_verify)

    bench = sub.add_parser("bench", help="离线跑内置数据集并输出评测报告")
    bench.add_argument("--limit", type=int, default=None, help="只跑前 N 条任务（默认全部 30 条）")
    bench.add_argument("--out", default=None, help="Markdown 报告输出路径")
    bench.add_argument("--json", default=None, help="逐任务明细 JSON 输出路径")
    bench.set_defaults(func=cmd_bench)
    return parser


def main(argv: list[str] | None = None) -> int:
    # 先加载 .env，保证所有子命令（不只是 Config.from_env 的路径）看到同一份配置；
    # 真实环境变量优先，所以命令行/系统环境仍可临时覆盖。
    load_dotenv()
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())

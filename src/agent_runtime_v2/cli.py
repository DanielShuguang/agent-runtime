"""命令行入口（骨架可运行部分）。

**本文件不 import restate**——保证在没装 Restate 的机器上也能跑 ``doctor`` / ``plan``。
真正的 ``run`` / ``resume`` / ``approve`` 子命令在 M3 之后加上（它们要连 Restate 服务）。
"""

from __future__ import annotations

import argparse
import json
import platform
import sys

from .audit.ledger import InMemoryLedger
from .config import Config, Envelope
from .domain.events import EventType
from .runtime.planner import ScriptedPlanner
from .tools.builtin import BUILTIN_TOOLS
from .tools.gateway import call_key


def cmd_doctor(args: argparse.Namespace) -> int:
    """打印环境与边界信封，用于开工前确认这台机器能不能跑。"""
    env = Envelope()
    cfg = Config.from_env()
    print("== env ==")
    print(f"python      : {platform.python_version()} ({sys.executable})")
    print(f"platform    : {platform.system()} {platform.release()}")
    print(f"database    : {cfg.database_url}")
    print(f"restate     : {cfg.restate_url}  (admin {cfg.restate_admin_url})")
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


def cmd_plan(args: argparse.Namespace) -> int:
    """用确定性计划器生成计划并打印 JSON（不连模型、不连 Restate）。"""
    planner = ScriptedPlanner(with_approval=args.approval)
    plan = planner.plan(args.task)
    print(json.dumps(plan.as_dict(), ensure_ascii=False, indent=2))
    if args.keys:
        print("\n== 幂等键预览（纯函数，重放时一致）==")
        for step in plan.steps:
            if step.kind == "tool" and step.tool:
                key = call_key("run_demo", step.step_id, step.tool, step.args)
                print(f"  {step.step_id} {step.tool:<12} {key}")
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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="arv2", description="agent-runtime-v2（骨架）")
    sub = parser.add_subparsers(dest="command", required=True)

    doctor = sub.add_parser("doctor", help="环境与边界检查")
    doctor.set_defaults(func=cmd_doctor)

    plan = sub.add_parser("plan", help="用确定性计划器生成计划")
    plan.add_argument("--task", default="调研 MCP 协议的现状")
    plan.add_argument("--approval", action="store_true", help="让 send_email 步骤需要审批")
    plan.add_argument("--keys", action="store_true", help="同时预览每步的幂等键")
    plan.set_defaults(func=cmd_plan)

    demo = sub.add_parser("ledger-demo", help="内存账本走一遍生命周期")
    demo.add_argument("--task", default="调研 MCP 协议的现状")
    demo.set_defaults(func=cmd_ledger_demo)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())

"""单任务长跑演练：一个 run 连续执行 ``--steps`` 个工具步骤，默认 30 分钟。

目的不是压性能，而是回答第 1 条需求："Agent 跑 30 分钟以上不丢上下文"。
每一步都是一个真实的 ``ctx.run`` + 审计事件，跑完可以对照事件数、步数与耗时。
工具是本地慢探针（``asyncio.sleep``），不联网，避免把外部延迟误当成运行时问题。

用法::

    .venv\\Scripts\\python.exe scripts\\long_task.py --minutes 30 --steps 6
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from agent_runtime_v2.audit.db import Database
from agent_runtime_v2.audit.ledger import SqliteLedger
from agent_runtime_v2.runtime.local import LocalRuntime, RuntimeOptions
from agent_runtime_v2.runtime.planner import Plan, Step
from agent_runtime_v2.tools.gateway import Gateway, ToolSpec


class SlowPlanner:
    """把总时长平均切成 N 步，每步一个慢工具调用。"""

    def __init__(self, total_seconds: float, steps: int) -> None:
        self.per_step = total_seconds / steps
        self.steps = steps

    def plan(self, task: str, *, user_id: str = "") -> Plan:
        return Plan(
            steps=[
                Step(f"s{i}", tool="slow_probe", args={"index": i, "seconds": self.per_step})
                for i in range(self.steps)
            ]
        )


def build_gateway() -> Gateway:
    async def slow_probe(index: int, seconds: float) -> dict[str, Any]:
        await asyncio.sleep(seconds)
        return {"index": index, "slept_s": round(seconds, 3)}

    specs = {
        "slow_probe": ToolSpec("slow_probe", required=("index", "seconds"), fn=slow_probe),
    }
    return Gateway(specs, allowed=frozenset(specs), side_effects=None, timeout_s=3600.0)


async def main_async(args: argparse.Namespace) -> int:
    total = args.minutes * 60
    workdir = Path(tempfile.mkdtemp(prefix="arv2-long-"))
    db = Database(f"sqlite:///{workdir / 'long.db'}")
    runtime = LocalRuntime(
        db,
        ledger=SqliteLedger(db),
        planner=SlowPlanner(total, args.steps),
        gateway=build_gateway(),
        options=RuntimeOptions(tool_timeout_s=max(60.0, total), approval_timeout_s=3600),
    )
    started = time.perf_counter()
    run_id = runtime.submit("30 分钟长任务演练", user_id="long", org_id="long-org")

    async def heartbeat() -> None:
        # 每分钟打一行，父进程/人可以直接看到"还在跑、事件在增长"。
        while True:
            await asyncio.sleep(60)
            state = runtime.get_state(run_id)
            print(
                f"[{time.perf_counter() - started:7.1f}s] 状态={state.status} "
                f"事件={state.event_count} 已完成步骤="
                f"{sum(1 for s in state.steps.values() if s.status == 'done')}/{args.steps}",
                flush=True,
            )

    hb = asyncio.create_task(heartbeat())
    try:
        summary = await runtime.execute(run_id)
    finally:
        hb.cancel()
    elapsed = time.perf_counter() - started
    runtime.verify(run_id)
    state = runtime.get_state(run_id)
    print(
        f"完成：状态={summary['status']} 步骤={len(summary['steps'])}/{args.steps} "
        f"事件={summary['event_count']} 耗时={elapsed:.1f}s 链校验=通过",
        flush=True,
    )
    runtime.close()
    return 0 if summary["status"] == "completed" and len(state.steps) == args.steps else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="单任务长跑演练（默认 30 分钟）")
    parser.add_argument("--minutes", type=float, default=30.0, help="总时长（分钟）")
    parser.add_argument("--steps", type=int, default=6, help="拆成几步，默认 6")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.minutes <= 0 or args.steps <= 0:
        print("minutes/steps 必须为正数", file=sys.stderr)
        return 2
    return asyncio.run(main_async(args))


if __name__ == "__main__":
    sys.exit(main())

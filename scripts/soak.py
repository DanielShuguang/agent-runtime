"""长时间稳定性演练：多 worker 并发跑本地 durable 运行时，统计吞吐、尾延迟与审计完整性。

用法（PowerShell）::

    .venv\\Scripts\\python.exe scripts\\soak.py --duration 1800 --concurrency 4
    .venv\\Scripts\\python.exe scripts\\soak.py --duration 60 --json .data\\soak.json

演练**不联网**：工具是内存假实现，压力集中在账本事务、journal 写入与恢复路径上，
这正是"30 分钟长任务"真正会压到的部分（外部搜索延迟不应决定本地稳定性的结论）。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from agent_runtime.audit.db import Database
from agent_runtime.audit.ledger import SqliteLedger
from agent_runtime.config import Config, Envelope
from agent_runtime.runtime.local import LocalRuntime, RuntimeOptions
from agent_runtime.tools.gateway import Gateway, ToolSpec


def build_gateway() -> Gateway:
    """两工具的最小闭环：搜索 + 收尾，足够覆盖 intent/call/result 三段 durable。"""

    async def web_search(query: str) -> dict[str, Any]:
        await asyncio.sleep(0)  # 让出事件循环，模拟真实 await 点
        return {"query": query, "items": [{"title": "T", "url": "https://example.com/a"}]}

    specs = {
        "web_search": ToolSpec("web_search", required=("query",), fn=web_search),
    }
    return Gateway(specs, allowed=frozenset(specs), side_effects=None, timeout_s=5.0)


class OneStepPlanner:
    """只有一步搜索的计划，保证单次迭代足够短、样本量足够大。"""

    def plan(self, task: str, *, user_id: str = ""):
        from agent_runtime.runtime.planner import Plan, Step

        return Plan(steps=[Step("s1", tool="web_search", args={"query": task})])


async def one_run(db: Database, index: int) -> dict[str, Any]:
    """执行一次完整 run 并校验哈希链；异常转成失败样本而不是中断演练。"""
    started = time.perf_counter()
    runtime = LocalRuntime(
        db,
        ledger=SqliteLedger(db),
        planner=OneStepPlanner(),
        gateway=build_gateway(),
        options=RuntimeOptions(tool_timeout_s=5.0),
        # 压测本身要跑几十万次 run，必须显式放宽“每日 run 数”信封，
        # 否则 2000 次之后全部被拒，测到的是拒绝路径而不是账本写入路径。
        config=Config(envelope=Envelope(max_runs_per_day=10_000_000)),
    )
    try:
        summary = await runtime.run(f"压测任务 {index}", user_id="soak", org_id="soak-org")
        runtime.verify(summary["run_id"])
        return {
            "ok": summary["status"] == "completed",
            "seconds": time.perf_counter() - started,
            "events": summary["event_count"],
            "status": summary["status"],
        }
    except Exception as exc:  # noqa: BLE001 - 演练要记录失败而不是退出
        return {
            "ok": False,
            "seconds": time.perf_counter() - started,
            "events": 0,
            "status": f"{type(exc).__name__}: {exc}"[:300],
        }
    # 注意：不要在这里 close runtime——db 由 worker 整个生命周期复用。


async def worker(db_path: Path, worker_id: int, deadline: float, results: list[dict[str, Any]]) -> None:
    """每个 worker 独立的 SQLite 连接，直到截止时间；最多跑 20000 次防跑飞。"""
    db = Database(f"sqlite:///{db_path}")
    index = 0
    while time.monotonic() < deadline and index < 20000:
        results.append(await one_run(db, worker_id * 100000 + index))
        index += 1
    db.close()


def percentile(values: list[float], ratio: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    position = min(len(ordered) - 1, round(ratio * (len(ordered) - 1)))
    return ordered[position]


async def main_async(args: argparse.Namespace) -> int:
    workdir = Path(tempfile.mkdtemp(prefix="agent-runtime-soak-"))
    db_path = workdir / "soak.db"
    deadline = time.monotonic() + args.duration
    started = time.perf_counter()
    results: list[dict[str, Any]] = []
    await asyncio.gather(
        *(worker(db_path, i, deadline, results) for i in range(args.concurrency))
    )
    elapsed = time.perf_counter() - started

    ok = [r for r in results if r["ok"]]
    seconds = [r["seconds"] for r in results]
    events = sum(int(r["events"]) for r in results)
    report = {
        "duration_s": round(elapsed, 2),
        "concurrency": args.concurrency,
        "runs": len(results),
        "ok": len(ok),
        "failed": len(results) - len(ok),
        "success_rate": round(len(ok) / len(results), 4) if results else 0.0,
        "runs_per_second": round(len(results) / elapsed, 2) if elapsed > 0 else 0.0,
        "events_total": events,
        "events_per_second": round(events / elapsed, 1) if elapsed > 0 else 0.0,
        "latency_p50_ms": round(percentile(seconds, 0.50) * 1000, 2),
        "latency_p95_ms": round(percentile(seconds, 0.95) * 1000, 2),
        "latency_max_ms": round(max(seconds) * 1000, 2) if seconds else 0.0,
        "latency_stdev_ms": round(statistics.pstdev(seconds) * 1000, 2) if len(seconds) > 1 else 0.0,
        "failures": [r for r in results if not r["ok"]][:5],
    }
    text = (
        f"## 稳定性演练报告\n\n"
        f"- 时长：{report['duration_s']} 秒，并发：{report['concurrency']}\n"
        f"- 运行：{report['runs']} 次，成功 {report['ok']}，失败 {report['failed']}"
        f"（成功率 {report['success_rate']:.2%}）\n"
        f"- 吞吐：{report['runs_per_second']} run/s，{report['events_per_second']} 事件/s\n"
        f"- 延迟：p50 {report['latency_p50_ms']} ms，p95 {report['latency_p95_ms']} ms，"
        f"最大 {report['latency_max_ms']} ms\n"
    )
    print(text)
    if args.json:
        Path(args.json).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"JSON 已写入 {args.json}")
    return 0 if report["failed"] == 0 else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="并发稳定性演练（离线假工具）")
    parser.add_argument("--duration", type=float, default=1800, help="演练秒数，默认 1800（30 分钟）")
    parser.add_argument("--concurrency", type=int, default=4, help="并发 worker 数")
    parser.add_argument("--json", default="", help="把 JSON 报告写到该路径")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.concurrency < 1:
        print("并发数必须 ≥ 1", file=sys.stderr)
        return 2
    return asyncio.run(main_async(args))


if __name__ == "__main__":
    sys.exit(main())

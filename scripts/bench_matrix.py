"""对比矩阵演练：同一任务集跑两个本地 harness 变体，产出可复现的对比表。

这是第 6 条需求（Benchmark 量化）的最小可运行样例：

* 适配器完全可替换（``HarnessAdapter`` 只有 run/cancel 两个方法）；
* 两种变体共用同一任务集、同一打分口径、同一随机种子；
* 报告里恢复成功率显示"未测量"——本次没有崩溃恢复样本，不能写成 0%。

真实模型对比只需实现一个调用模型的 ``HarnessAdapter``（见 docs/05），
本脚本不联网、不需要 API key。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import platform
import sys
import tempfile
from datetime import datetime
from pathlib import Path

from agent_runtime_v2.eval.datasets import ALL_TASKS
from agent_runtime_v2.eval.local_adapter import LocalHarnessAdapter, offline_tool_specs
from agent_runtime_v2.eval.runner import compare, summarize, to_markdown
from agent_runtime_v2.runtime.planner import ScriptedPlanner


def build_adapters(workdir: Path) -> list:
    """两个 harness 变体：免审批基线，以及显式走审批路径的版本。"""
    return [
        LocalHarnessAdapter(
            planner=ScriptedPlanner(),
            tools=offline_tool_specs(workdir / "outbox-baseline"),
            name="local-scripted",
        ),
        LocalHarnessAdapter(
            planner=ScriptedPlanner(with_approval=True),
            tools=offline_tool_specs(workdir / "outbox-approval"),
            name="local-approval",
            auto_approve=True,
        ),
    ]


def render_report(table: str) -> str:
    """给表格补上环境、口径与限制说明，保证报告脱离脚本也能读懂。"""
    stamp = datetime.now().astimezone().isoformat(timespec="seconds")
    header = (
        "# 本地 Harness 对比报告（离线基线）\n\n"
        f"- 生成时间：{stamp}\n"
        f"- 环境：Python {platform.python_version()} / {platform.system()} "
        f"{platform.release()}（{sys.executable}）\n"
        "- 口径：同一任务集、同一打分口径、固定 seed=7，并发 4；"
        "两种适配器均为本地实现。\n"
        "- 限制：`local-scripted` 与 `local-approval` 是同一实现的两种 harness 变体，"
        "不是两个模型；成本为 0，恢复成功率未测量（没有崩溃恢复样本）。\n"
        "- 真实模型接入方式见 docs/05-benchmark.md 与 `HarnessAdapter` 协议。\n\n"
    )
    return header + table


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="本地 harness 对比矩阵（离线）")
    parser.add_argument("--limit", type=int, default=None, help="只跑前 N 条任务")
    parser.add_argument("--repeats", type=int, default=1, help="每条任务重复次数")
    parser.add_argument("--out", default=None, help="Markdown 报告路径")
    parser.add_argument("--json", default=None, help="明细 JSON 路径")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    tasks = list(ALL_TASKS)
    if args.limit is not None:
        if args.limit < 1:
            print("错误：--limit 必须 >= 1")
            return 2
        tasks = tasks[: args.limit]

    with tempfile.TemporaryDirectory(prefix="arv2-matrix-") as tmp:
        adapters = build_adapters(Path(tmp))
        rows = asyncio.run(
            compare(tasks, adapters, repeats=args.repeats, concurrency=4, seed=7)
        )
    table = to_markdown(summarize(rows))
    markdown = render_report(table)
    print(markdown)
    if args.out:
        Path(args.out).write_text(markdown + "\n", encoding="utf-8")
        print(f"报告已写入：{args.out}")
    if args.json:
        Path(args.json).write_text(
            json.dumps(rows, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        print(f"明细已写入：{args.json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

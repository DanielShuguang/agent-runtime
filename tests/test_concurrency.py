"""并发与高负载测试：多连接写同一账本时必须保持序号与哈希链完整。

对应第 1 条需求（30 分钟长任务）与第 6 条需求（量化）：单个 run 的稳定性之外，
还要证明"多个 run 同时写一个审计库"不会互相踩脏。
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from agent_runtime_v2.audit.db import Database
from agent_runtime_v2.audit.ledger import SqliteLedger
from agent_runtime_v2.audit.side_effects import SideEffectStore
from agent_runtime_v2.domain.state import STATUS_COMPLETED
from agent_runtime_v2.runtime.local import LocalRuntime, RuntimeOptions
from tests.test_runtime import Calls, make_gateway


def _runtime(tmp_path: Path, calls: Calls) -> LocalRuntime:
    db = Database(f"sqlite:///{tmp_path / 'concurrent.db'}")
    gateway = make_gateway(calls)
    gateway.side_effects = SideEffectStore(db)
    return LocalRuntime(
        db,
        ledger=SqliteLedger(db),
        gateway=gateway,
        options=RuntimeOptions(tool_timeout_s=5.0),
    )


def test_concurrent_runs_keep_chain_integrity(tmp_path: Path) -> None:
    """12 个 run 并发写同一个 SQLite 文件：全部完成，且每个 run 的链可校验。"""

    async def run_one(index: int) -> dict:
        runtime = _runtime(tmp_path, Calls())
        try:
            return await runtime.run(f"并发任务 {index}", user_id="u1", org_id="org1")
        finally:
            runtime.close()

    async def main() -> list[dict]:
        return await asyncio.gather(*(run_one(i) for i in range(12)))

    summaries = asyncio.run(main())
    assert len({s["run_id"] for s in summaries}) == 12
    assert all(s["status"] == STATUS_COMPLETED for s in summaries)

    db = Database(f"sqlite:///{tmp_path / 'concurrent.db'}")
    ledger = SqliteLedger(db)
    for summary in summaries:
        ledger.verify_chain(summary["run_id"])
        seqs = [event.seq for event in ledger.read(summary["run_id"])]
        assert seqs == list(range(1, len(seqs) + 1)), "每个 run 的 seq 必须连续"
    db.close()


def test_sequential_volume_reuses_one_runtime(tmp_path: Path) -> None:
    """同一 runtime 连续跑 30 个任务：事件数线性增长，链始终完整。"""
    calls = Calls()
    runtime = _runtime(tmp_path, calls)
    run_ids: list[str] = []
    for index in range(30):
        summary = asyncio.run(runtime.run(f"批量任务 {index}", user_id="u1", org_id="org1"))
        assert summary["status"] == STATUS_COMPLETED
        run_ids.append(summary["run_id"])
    for run_id in run_ids:
        runtime.verify(run_id)
    assert calls.counts["send_email"] == 30
    runtime.close()

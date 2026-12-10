"""存储层测试：SQLite 账本、事务并发、副作用幂等表。

这些测试**不依赖 Restate、网络与模型**，是"审计真相"能独立成立的最小证据。
"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from agent_runtime_v2.audit.db import Database
from agent_runtime_v2.audit.ledger import InMemoryLedger, SqliteLedger
from agent_runtime_v2.audit.side_effects import SideEffectStore
from agent_runtime_v2.domain.events import EventType, InvariantError
from agent_runtime_v2.domain.state import STATUS_COMPLETED
from agent_runtime_v2.runtime.planner import ScriptedPlanner

RUN = "run_sqlite"


def _db(tmp_path: Path) -> Database:
    return Database(f"sqlite:///{tmp_path / 'audit.db'}")


def _lifecycle(ledger: SqliteLedger, run_id: str = RUN) -> None:
    ledger.append(run_id, EventType.RUN_CREATED, {"task": "调研 MCP", "org_id": "org_1", "user_id": "u_1"})
    ledger.append(run_id, EventType.RUN_CLAIMED, {"fence": 1, "owner": "w-a"})
    plan = ScriptedPlanner().plan("调研 MCP").as_dict()["steps"]
    ledger.append(run_id, EventType.PLAN_READY, {"plan": plan})
    ledger.append(run_id, EventType.STEP_STARTED, {"step_id": "s1"})
    ledger.append(
        run_id,
        EventType.TOOL_INTENT,
        {"step_id": "s1", "call_key": "call_1", "tool": "web_search"},
    )
    ledger.append(
        run_id,
        EventType.TOOL_RESULT,
        {"step_id": "s1", "call_key": "call_1", "result": {"items": []}},
    )
    ledger.append(run_id, EventType.STEP_COMPLETED, {"step_id": "s1", "result": {"items": []}})


def test_sqlite_ledger_folds_and_verifies(tmp_path: Path) -> None:
    db = _db(tmp_path)
    ledger = SqliteLedger(db)
    _lifecycle(ledger)

    ledger.verify_chain(RUN)
    state = ledger.state(RUN)
    assert state.run_id == RUN
    assert state.status == "running"
    assert state.steps["s1"].status == "done"
    assert state.tool_calls == 1
    assert ledger.count(RUN) == 7
    assert ledger.runs() == [RUN]
    db.close()


def test_ledger_persists_across_reopen(tmp_path: Path) -> None:
    """重启后审计仍在：这是崩溃恢复与"审计可重算"的前提。"""
    url = f"sqlite:///{tmp_path / 'audit.db'}"
    first = SqliteLedger(Database(url))
    _lifecycle(first)
    first.db.close()

    second = SqliteLedger(Database(url))
    second.append(RUN, EventType.RUN_COMPLETED, {"steps_total": 1})
    second.verify_chain(RUN)
    state = second.state(RUN)
    assert state.status == STATUS_COMPLETED
    assert state.last_seq == 8
    second.db.close()


def test_tampered_payload_is_detected(tmp_path: Path) -> None:
    """直接改库里的 payload（摘要不动）必须被链校验抓到。"""
    db = _db(tmp_path)
    ledger = SqliteLedger(db)
    _lifecycle(ledger)
    with db.tx() as cur:
        cur.execute(
            "UPDATE events SET payload = ? WHERE run_id = ? AND seq = 2",
            ('{"fence":99,"owner":"attacker"}', RUN),
        )
    with pytest.raises(InvariantError, match="摘要不匹配"):
        ledger.verify_chain(RUN)
    db.close()


def test_append_after_terminal_is_rejected_before_write(tmp_path: Path) -> None:
    """I6 在 append 时拦截，账本里不应留下终态之后的脏事件。"""
    db = _db(tmp_path)
    ledger = SqliteLedger(db)
    ledger.append(RUN, EventType.RUN_CREATED, {"task": "t", "org_id": "o", "user_id": "u"})
    ledger.append(RUN, EventType.RUN_COMPLETED, {"steps_total": 0})
    with pytest.raises(InvariantError, match="I6"):
        ledger.append(RUN, EventType.STEP_STARTED, {"step_id": "s1"})
    assert ledger.count(RUN) == 2
    db.close()


def test_concurrent_appends_do_not_interleave(tmp_path: Path) -> None:
    """多连接并发追加：seq 必须连续、链不能分叉。

    每个线程用自己的连接（真实的跨连接锁），而不是共享一把 Python 锁。
    """
    url = f"sqlite:///{tmp_path / 'audit.db'}"
    Database(url).close()  # 先建表，避免并发 executescript 抢锁
    SqliteLedger(Database(url)).append(
        RUN, EventType.RUN_CREATED, {"task": "t", "org_id": "o", "user_id": "u"}
    )
    errors: list[BaseException] = []

    def worker(index: int) -> None:
        try:
            ledger = SqliteLedger(Database(url))
            for _ in range(10):
                ledger.append(RUN, EventType.BUDGET_EXCEEDED, {"kind": f"w{index}"})
            ledger.db.close()
        except Exception as exc:  # noqa: BLE001 - 测试里要把线程内任何失败带回主线程
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors, errors
    checker = SqliteLedger(Database(url))
    checker.verify_chain(RUN)
    assert checker.count(RUN) == 41
    assert [e.seq for e in checker.read(RUN)] == list(range(1, 42))
    checker.db.close()


def test_append_structure_rules_are_shared(tmp_path: Path) -> None:
    """首条必须是 run.created、run.created 不能重复——两个实现契约一致。"""
    db = _db(tmp_path)
    ledgers = [InMemoryLedger(), SqliteLedger(db)]
    try:
        for ledger in ledgers:
            with pytest.raises(InvariantError, match="首条事件必须是 run.created"):
                ledger.append(RUN, EventType.RUN_CLAIMED, {"fence": 1})
            ledger.append(
                RUN, EventType.RUN_CREATED, {"task": "t", "org_id": "o", "user_id": "u"}
            )
            with pytest.raises(InvariantError, match="不能重复创建"):
                ledger.append(RUN, EventType.RUN_CREATED, {"task": "t"})
            assert len(ledger.read(RUN)) == 1
    finally:
        db.close()


def test_side_effect_store_is_first_writer_wins(tmp_path: Path) -> None:
    db = _db(tmp_path)
    store = SideEffectStore(db)
    assert store.get("call_x") is None
    assert store.put("call_x", channel="send_email", result={"external_id": "m1"}, external_id="m1")
    # 第二次写入不覆盖，也不报错：由上层返回 deduped=True。
    assert not store.put("call_x", channel="send_email", result={"external_id": "m2"})
    record = store.get("call_x")
    assert record is not None
    assert record.channel == "send_email"
    assert record.result == {"external_id": "m1"}
    assert record.external_id == "m1"
    assert store.count("send_email") == 1
    db.close()


def test_run_metadata_is_recorded(tmp_path: Path) -> None:
    db = _db(tmp_path)
    ledger = SqliteLedger(db)
    ledger.append(
        "run_meta",
        EventType.RUN_CREATED,
        {"task": "写周报", "org_id": "org_1", "user_id": "u_9"},
    )
    rows = db.query("SELECT org_id, user_id, task FROM runs WHERE run_id = ?", ("run_meta",))
    assert rows[0]["org_id"] == "org_1"
    assert rows[0]["user_id"] == "u_9"
    assert rows[0]["task"] == "写周报"
    db.close()

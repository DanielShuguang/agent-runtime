"""append-only 审计账本。

本文件提供三样东西：

1. :class:`Ledger` —— 账本契约（``Protocol``）。任何实现（内存 / SQLite / Postgres）都要满足。
2. :class:`InMemoryLedger` —— 内存参考实现，供契约测试与本地演练使用。
3. :class:`SqliteLedger` —— **生产路径**，落盘、进程重启后仍可校验与折叠。

规格：``docs/02-event-model.md``；处置决策：``docs/03-restate-mapping.md``。
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any, Protocol, runtime_checkable

from ..domain.events import GENESIS, Event, EventType, InvariantError, make_event
from ..domain.state import RunState, fold
from .db import Database


class LedgerError(RuntimeError):
    """账本层的可恢复错误（并发冲突、重复追加）。"""


def validate_fold(events: Sequence[Event], event: Event) -> None:
    """写入前先折叠一遍：拒绝会产生非法状态的记录。

    结构校验（``check_append``）只能看出事件类型是否该出现；I4/I5/I7/I8 依赖
    已有状态（有没有对应 intent、审批是否未决、fence 是否递增）。这些不变量如果
    等到读取时才检查，一条写错的记录就会让整个 run 永久不可读，而且 ``verify``
    仍然显示哈希链完好。宁可在写入时拒绝，也不留下"确定非法"的审计记录。

    这里捕获所有异常（包括畸形 payload 引起的 ``KeyError``/``TypeError``），
    因为它们对账本来说都意味着"这条记录无法折叠"，而不是调用方的业务错误。
    """
    try:
        fold([*events, event])
    except Exception as exc:  # 统一转成不变量错误，保留原始文本
        raise InvariantError(
            f"拒绝写入 {event.type}#{event.seq}：{exc}（写入期校验，账本不留非法记录）"
        ) from exc


def check_append(previous_type: str | None, etype: str, run_id: str) -> None:
    """写入前的结构校验，两个实现共用，保证契约一致。

    三条规则都来自事件模型，而不是实现细节：
    - 一个 run 的第一条事件必须是 ``run.created``（否则折叠时缺 run_id/org_id）；
    - ``run.created`` 只能出现一次（重复会把已推进的状态"倒带"）；
    - 终态之后不得再追加（I6，且不能把脏事件留在账本里）。
    """
    if previous_type is None:
        if etype != EventType.RUN_CREATED:
            raise InvariantError(f"{run_id} 的首条事件必须是 run.created，实际 {etype}（I1）")
        return
    if etype == EventType.RUN_CREATED:
        raise InvariantError(f"{run_id} 已存在 run.created，不能重复创建（I1）")
    if previous_type in EventType.TERMINAL:
        raise InvariantError(f"{run_id} 已终止（{previous_type}），不得再追加 {etype}（I6）")


#: SQLite 落地 DDL（S3 使用）。``payload`` 存 JSON 文本，查询时用 ``json_extract``。
#: 注意：不要假设 payload 里的字段是列——v1 踩过 ``no such column: call_key``。
SQLITE_DDL = """
CREATE TABLE IF NOT EXISTS events (
    run_id      TEXT NOT NULL,
    seq         INTEGER NOT NULL,
    type        TEXT NOT NULL,
    at          TEXT NOT NULL,
    actor       TEXT NOT NULL,
    payload     TEXT NOT NULL,
    prev_digest TEXT NOT NULL,
    digest      TEXT NOT NULL,
    org_id      TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (run_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_events_type ON events (run_id, type);

-- 副作用表：Restate 保证"不重复执行"，但它不知道外部世界发生了什么。
-- 对外保险仍然要幂等键（docs/08 最后一条）。
CREATE TABLE IF NOT EXISTS side_effects (
    idempotency_key TEXT PRIMARY KEY,
    channel         TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    external_id     TEXT
);
"""


@runtime_checkable
class Ledger(Protocol):
    """账本契约。"""

    def append(
        self,
        run_id: str,
        etype: str,
        payload: Mapping[str, Any] | None = None,
        *,
        actor: str = "system",
    ) -> Event:
        """追加一条事件并返回它（含分配好的 seq 与 digest）。"""
        ...

    def read(self, run_id: str, after_seq: int = 0) -> list[Event]:
        """按 seq 升序读出事件。"""
        ...

    def state(self, run_id: str) -> RunState:
        """折叠出当前状态。"""
        ...

    def verify_chain(self, run_id: str) -> None:
        """校验 I1–I3，不通过抛 :class:`InvariantError`。"""
        ...

    def runs(self) -> list[str]:
        """所有已知 run_id。"""
        ...


class InMemoryLedger:
    """单进程内存账本。

    .. warning::
       仅供测试与本地演练。它不持久、不并发安全（单线程假设），不可用于演示"崩溃恢复"——
       崩溃后内存就没了，恢复时要用 SQLite 实现。
    """

    def __init__(self) -> None:
        self._events: dict[str, list[Event]] = {}

    def append(
        self,
        run_id: str,
        etype: str,
        payload: Mapping[str, Any] | None = None,
        *,
        actor: str = "system",
    ) -> Event:
        events = self._events.setdefault(run_id, [])
        check_append(events[-1].type if events else None, etype, run_id)
        seq = len(events) + 1
        prev_digest = events[-1].digest if events else GENESIS
        event = make_event(
            run_id=run_id,
            seq=seq,
            etype=etype,
            payload=payload,
            actor=actor,
            prev_digest=prev_digest,
        )
        validate_fold(events, event)
        events.append(event)
        return event

    def read(self, run_id: str, after_seq: int = 0) -> list[Event]:
        return [e for e in self._events.get(run_id, []) if e.seq > after_seq]

    def state(self, run_id: str) -> RunState:
        return fold(self.read(run_id))

    def verify_chain(self, run_id: str) -> None:
        prev = GENESIS
        for expected_seq, event in enumerate(self._events.get(run_id, []), start=1):
            if event.seq != expected_seq:
                raise InvariantError(f"{run_id} seq 不连续：期望 {expected_seq}，实际 {event.seq}")
            if event.prev_digest != prev:
                raise InvariantError(f"{run_id}#{event.seq} prev_digest 断裂（I2）")
            event.verify()
            prev = event.digest

    def runs(self) -> list[str]:
        return sorted(self._events)


class SqliteLedger:
    """SQLite 账本。生产路径；也是崩溃演练里"重启后审计还在"的证据来源。

    与 :class:`InMemoryLedger` 的语义差异只有一处：``append`` 在 ``BEGIN IMMEDIATE``
    事务里读取上一条的 ``seq``/``digest`` 再写入，因此多进程并发追加不会出现
    "两条事件拿到同一个 seq"或链分叉。
    """

    def __init__(self, db: Database) -> None:
        self.db = db

    def append(
        self,
        run_id: str,
        etype: str,
        payload: Mapping[str, Any] | None = None,
        *,
        actor: str = "system",
    ) -> Event:
        body = dict(payload or {})
        with self.db.tx() as cur:
            last = cur.execute(
                "SELECT seq, digest, type, org_id FROM events "
                "WHERE run_id = ? ORDER BY seq DESC LIMIT 1",
                (run_id,),
            ).fetchone()
            check_append(last["type"] if last is not None else None, etype, run_id)
            seq = int(last["seq"]) + 1 if last is not None else 1
            prev_digest = str(last["digest"]) if last is not None else GENESIS
            event = make_event(
                run_id=run_id,
                seq=seq,
                etype=etype,
                payload=body,
                actor=actor,
                prev_digest=prev_digest,
            )
            validate_fold(self.read(run_id), event)
            org_id = str(body.get("org_id") or (last["org_id"] if last is not None else ""))
            cur.execute(
                "INSERT INTO events "
                "(run_id, seq, type, at, actor, payload, prev_digest, digest, org_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    event.run_id,
                    event.seq,
                    event.type,
                    event.at,
                    event.actor,
                    json.dumps(body, ensure_ascii=False, sort_keys=True, default=str),
                    event.prev_digest,
                    event.digest,
                    org_id,
                ),
            )
            if etype == EventType.RUN_CREATED:
                # 登记表只服务查询；失败不影响账本（它是派生数据，可重建）。
                cur.execute(
                    "INSERT OR IGNORE INTO runs (run_id, org_id, user_id, task, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (
                        run_id,
                        org_id,
                        str(body.get("user_id", "")),
                        str(body.get("task", "")),
                        event.at,
                    ),
                )
            return event

    def read(self, run_id: str, after_seq: int = 0) -> list[Event]:
        rows = self.db.query(
            "SELECT run_id, seq, type, at, actor, payload, prev_digest, digest "
            "FROM events WHERE run_id = ? AND seq > ? ORDER BY seq ASC",
            (run_id, after_seq),
        )
        return [
            Event(
                run_id=row["run_id"],
                seq=int(row["seq"]),
                type=row["type"],
                at=row["at"],
                actor=row["actor"],
                payload=json.loads(row["payload"]),
                prev_digest=row["prev_digest"],
                digest=row["digest"],
            )
            for row in rows
        ]

    def state(self, run_id: str) -> RunState:
        state = fold(self.read(run_id))
        if not state.run_id:
            state.run_id = run_id
        return state

    def verify_chain(self, run_id: str) -> None:
        """校验 I1–I3。断点会精确报出 seq，便于对账定位。"""
        prev = GENESIS
        expected = 1
        for event in self.read(run_id):
            if event.seq != expected:
                raise InvariantError(
                    f"{run_id} seq 不连续：期望 {expected}，实际 {event.seq}（I1）"
                )
            if event.prev_digest != prev:
                raise InvariantError(f"{run_id}#{event.seq} prev_digest 断裂（I2）")
            event.verify()  # I3
            prev = event.digest
            expected += 1

    def runs(self) -> list[str]:
        rows = self.db.query("SELECT DISTINCT run_id FROM events ORDER BY run_id")
        return [str(row["run_id"]) for row in rows]

    def count(self, run_id: str) -> int:
        rows = self.db.query("SELECT COUNT(*) AS n FROM events WHERE run_id = ?", (run_id,))
        return int(rows[0]["n"])

    def rebuild_projection(self, run_id: str) -> RunState:
        """从事件全量重算投影。与 :meth:`state` 同义，保留此名以对应 v1 的 ``rebuild``。"""
        return self.state(run_id)

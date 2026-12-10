"""append-only 审计账本。

本文件提供两样东西：

1. :class:`Ledger` —— 账本契约（``Protocol``）。任何实现（内存 / SQLite / Postgres）都要满足。
2. :class:`InMemoryLedger` —— **可运行**的参考实现，供契约测试与本地演练使用。

SQLite 实现（生产路径）在 S3 补上，DDL 已在此给出，避免届时改表结构。

规格：``docs/02-event-model.md``；处置决策：``docs/03-restate-mapping.md``。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Protocol, runtime_checkable

from ..domain.events import GENESIS, Event, InvariantError, make_event
from ..domain.state import RunState, fold


class LedgerError(RuntimeError):
    """账本层的可恢复错误（并发冲突、重复追加）。"""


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


#: TODO(M3): ``SqliteLedger`` —— 用 :data:`SQLITE_DDL` 落地，
#: ``append`` 在 ``BEGIN IMMEDIATE`` 事务内分配 seq（防止并发交叉），
#: 其余方法与 InMemoryLedger 语义一致。搬 v1 的 ``store/event_store.py`` 改造。

"""副作用幂等表（对外世界的保险）。

为什么 Restate 之外还要这张表（``docs/08`` 最后一条）：
Restate 的"恰好一次"只覆盖它自己知道的世界——它不知道邮件到底发没发出去。
工具调用重放时，只要幂等键在表里，就直接复用上次结果，**不再触碰外部世界**。

表结构见 :data:`agent_runtime_v2.audit.db.CORE_SCHEMA` 中的 ``side_effects``。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from ..domain.events import canonical, utcnow_iso
from .db import Database


@dataclass(frozen=True, slots=True)
class SideEffect:
    """一次已经发生过的副作用。``result`` 是当时的返回值（重放时原样复用）。"""

    key: str
    channel: str
    result: Any
    external_id: str | None = None
    created_at: str = ""


class SideEffectStore:
    """幂等表读写。**只有"查"与"首次写入"两个动作**，不允许覆盖已有记录。"""

    def __init__(self, db: Database) -> None:
        self.db = db

    def get(self, key: str) -> SideEffect | None:
        rows = self.db.query(
            "SELECT idempotency_key, channel, result, external_id, created_at "
            "FROM side_effects WHERE idempotency_key = ?",
            (key,),
        )
        if not rows:
            return None
        row = rows[0]
        return SideEffect(
            key=row["idempotency_key"],
            channel=row["channel"],
            result=json.loads(row["result"]),
            external_id=row["external_id"],
            created_at=row["created_at"],
        )

    def put(
        self,
        key: str,
        *,
        channel: str,
        result: Any,
        external_id: str | None = None,
    ) -> bool:
        """首次写入返回 ``True``；键已存在返回 ``False`` 且**不覆盖**。

        不覆盖是刻意的：已有记录代表"外部世界已经发生过一次"，后来的结果如果不同，
        说明调用方没有遵守确定性幂等键，这时应当由上层对账告警，而不是悄悄改账。
        """
        with self.db.tx() as cur:
            cur.execute(
                "INSERT OR IGNORE INTO side_effects "
                "(idempotency_key, channel, result, created_at, external_id) "
                "VALUES (?, ?, ?, ?, ?)",
                (key, channel, canonical(result), utcnow_iso(), external_id),
            )
            return cur.rowcount == 1

    def count(self, channel: str | None = None) -> int:
        if channel is None:
            rows = self.db.query("SELECT COUNT(*) AS n FROM side_effects")
        else:
            rows = self.db.query("SELECT COUNT(*) AS n FROM side_effects WHERE channel = ?", (channel,))
        return int(rows[0]["n"])

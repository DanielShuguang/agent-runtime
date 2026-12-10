"""长期记忆存储（骨架）。

三条设计约束：
1. **每条记忆必须可溯源**到 ``run_id`` + ``seq``（否则评测时无法判断"是不是这条记忆导致的错误"）。
2. **写入只发生在 durable 回调里**（与审计同一位置），保证重放时不重复写记忆。
3. **跨租户不可见**：所有查询强制带 ``org_id``/``user_id``，没有"查全部"的接口。
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from agent_runtime_v2.audit.db import Database


@dataclass(slots=True)
class Fact:
    """一条记忆。``source`` 指回产生它的审计事件，是溯源的最小证据。"""

    key: str
    value: str
    scope: str = "user"            # user | org | run
    source_run_id: str = ""
    source_seq: int = 0
    confidence: float = 1.0
    tags: tuple[str, ...] = field(default_factory=tuple)

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "value": self.value,
            "scope": self.scope,
            "source_run_id": self.source_run_id,
            "source_seq": self.source_seq,
            "confidence": self.confidence,
            "tags": list(self.tags),
        }


#: SQLite DDL（M6 使用）。注意分区键在最前面，方便建索引与强制过滤。
SQLITE_DDL = """
CREATE TABLE IF NOT EXISTS memory_facts (
    org_id        TEXT NOT NULL,
    user_id       TEXT NOT NULL,
    key           TEXT NOT NULL,
    value         TEXT NOT NULL,
    scope         TEXT NOT NULL DEFAULT 'user',
    source_run_id TEXT NOT NULL DEFAULT '',
    source_seq    INTEGER NOT NULL DEFAULT 0,
    confidence    REAL NOT NULL DEFAULT 1.0,
    tags          TEXT NOT NULL DEFAULT '[]',
    updated_at    TEXT NOT NULL,
    PRIMARY KEY (org_id, user_id, key)
);

CREATE TABLE IF NOT EXISTS memory_episodes (
    org_id    TEXT NOT NULL,
    user_id   TEXT NOT NULL,
    run_id    TEXT NOT NULL,
    summary   TEXT NOT NULL,
    at        TEXT NOT NULL,
    PRIMARY KEY (org_id, user_id, run_id)
);
"""


class MemoryStore(Protocol):
    """记忆契约。故意保持窄：只有"读/写/删"三个动作，没有"搜索全部"。"""

    def recall(self, org_id: str, user_id: str, *, limit: int = 20) -> list[Fact]: ...

    def remember(self, org_id: str, user_id: str, fact: Fact) -> None: ...

    def forget(self, org_id: str, user_id: str, key: str) -> None: ...


#: 召回结果条数上限：防止调用方传 ``limit=10**9`` 把整库读进提示词。
MAX_RECALL_LIMIT = 200
#: 渲染进提示词时单条 value 的最大长度。
MAX_PROMPT_VALUE_CHARS = 300


def _utc_now() -> str:
    """统一的 UTC ISO 时间戳；固定微秒位，保证按文本排序等价于按时间排序。"""
    return datetime.now(UTC).isoformat(timespec="microseconds")


def _escape_like(term: str) -> str:
    """转义 LIKE 通配符，让 ``%``/``_`` 按字面量匹配（转义符为反斜杠）。"""
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _decode_tags(raw: str) -> tuple[str, ...]:
    """容错解析 tags；库里出现脏数据时退化为空元组，而不是让召回整体失败。"""
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return ()
    if not isinstance(parsed, list):
        return ()
    return tuple(str(item) for item in parsed)


def _fact_from_row(row: sqlite3.Row) -> Fact:
    return Fact(
        key=row["key"],
        value=row["value"],
        scope=row["scope"],
        source_run_id=row["source_run_id"],
        source_seq=int(row["source_seq"]),
        confidence=float(row["confidence"]),
        tags=_decode_tags(row["tags"]),
    )


def _bounded_limit(limit: int, default: int = 20) -> int:
    """把 limit 收敛到 ``[1, MAX_RECALL_LIMIT]``；非整数按默认值处理。"""
    try:
        value = int(limit)
    except (TypeError, ValueError):
        return default
    return max(1, min(value, MAX_RECALL_LIMIT))


class SqliteMemoryStore:
    """基于 SQLite 的记忆实现（事实表 + 会话摘要）。

    设计约束：
    - **写入只应在 durable 回调里调用**。与审计事件同一位置落库，重放时由
      durable 执行保证不重复写记忆；在普通步骤里直接写会破坏"重放不产生副作用"。
    - 所有查询强制带 ``(org_id, user_id)``，没有"查全部"的接口。
    - 事实按主键 ``(org_id, user_id, key)`` UPSERT；tags 以 JSON 文本存储。
    - 全部 SQL 参数化，写操作统一走 :meth:`Database.tx`。
    """

    def __init__(self, db: Database) -> None:
        self.db = db
        # 只建 memory 两张表，不重复建审计核心表（Database 已负责）。
        db.connection.executescript(SQLITE_DDL)

    # ------------------------------------------------------------------ 事实
    def remember(self, org_id: str, user_id: str, fact: Fact) -> None:
        """写入/覆盖一条事实。同一 ``(org_id, user_id, key)`` 只保留最新值。"""
        tags = json.dumps(list(fact.tags), ensure_ascii=False)
        with self.db.tx() as cur:
            cur.execute(
                """
                INSERT INTO memory_facts (
                    org_id, user_id, key, value, scope,
                    source_run_id, source_seq, confidence, tags, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(org_id, user_id, key) DO UPDATE SET
                    value = excluded.value,
                    scope = excluded.scope,
                    source_run_id = excluded.source_run_id,
                    source_seq = excluded.source_seq,
                    confidence = excluded.confidence,
                    tags = excluded.tags,
                    updated_at = excluded.updated_at
                """,
                (
                    org_id,
                    user_id,
                    fact.key,
                    fact.value,
                    fact.scope,
                    fact.source_run_id,
                    fact.source_seq,
                    fact.confidence,
                    tags,
                    _utc_now(),
                ),
            )

    def recall(
        self,
        org_id: str,
        user_id: str,
        *,
        limit: int = 20,
        scope: str | None = None,
        query: str | None = None,
        min_confidence: float = 0.0,
    ) -> list[Fact]:
        """按租户边界召回事实，按置信度、更新时间倒序。

        ``query`` 非空时对 ``key``/``value`` 做 LIKE 匹配，``%`` 与 ``_`` 按字面量处理。
        """
        sql = [
            "SELECT key, value, scope, source_run_id, source_seq, confidence, tags",
            "FROM memory_facts WHERE org_id = ? AND user_id = ?",
        ]
        params: list[object] = [org_id, user_id]
        if scope is not None:
            sql.append("AND scope = ?")
            params.append(scope)
        if min_confidence > 0:
            sql.append("AND confidence >= ?")
            params.append(min_confidence)
        term = (query or "").strip()
        if term:
            pattern = f"%{_escape_like(term)}%"
            sql.append("AND (key LIKE ? ESCAPE '\\' OR value LIKE ? ESCAPE '\\')")
            params.extend((pattern, pattern))
        sql.append("ORDER BY confidence DESC, updated_at DESC LIMIT ?")
        params.append(_bounded_limit(limit))
        rows = self.db.query(" ".join(sql), tuple(params))
        return [_fact_from_row(row) for row in rows]

    def forget(self, org_id: str, user_id: str, key: str) -> None:
        """删除一条事实；不存在时静默成功（幂等）。"""
        with self.db.tx() as cur:
            cur.execute(
                "DELETE FROM memory_facts WHERE org_id = ? AND user_id = ? AND key = ?",
                (org_id, user_id, key),
            )

    # ---------------------------------------------------------------- 会话摘要
    def remember_episode(self, org_id: str, user_id: str, run_id: str, summary: str) -> None:
        """写入/覆盖一次运行的会话摘要（同一 run 只保留最新摘要）。"""
        with self.db.tx() as cur:
            cur.execute(
                """
                INSERT INTO memory_episodes (org_id, user_id, run_id, summary, at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(org_id, user_id, run_id) DO UPDATE SET
                    summary = excluded.summary,
                    at = excluded.at
                """,
                (org_id, user_id, run_id, summary, _utc_now()),
            )

    def recall_episodes(self, org_id: str, user_id: str, *, limit: int = 10) -> list[dict]:
        """按时间倒序召回会话摘要；只返回当前租户的数据。"""
        rows = self.db.query(
            """
            SELECT run_id, summary, at FROM memory_episodes
            WHERE org_id = ? AND user_id = ?
            ORDER BY at DESC LIMIT ?
            """,
            (org_id, user_id, _bounded_limit(limit, default=10)),
        )
        return [dict(row) for row in rows]

    # ------------------------------------------------------------------ 辅助
    def format_for_prompt(self, org_id: str, user_id: str, *, limit: int = 10) -> str:
        """把召回结果渲染成中文提示块；没有记忆时返回空字符串。"""
        facts = self.recall(org_id, user_id, limit=limit)
        if not facts:
            return ""
        lines = ["## 已记住的长期记忆（仅供参考，可能不完整）"]
        for fact in facts:
            value = fact.value
            if len(value) > MAX_PROMPT_VALUE_CHARS:
                value = value[:MAX_PROMPT_VALUE_CHARS] + "…"
            lines.append(f"- [{fact.scope}] {fact.key}: {value}")
        return "\n".join(lines)

    def count(self, org_id: str, user_id: str) -> int:
        """当前租户的事实条数（只统计该用户，不暴露全局量）。"""
        rows = self.db.query(
            "SELECT COUNT(*) AS n FROM memory_facts WHERE org_id = ? AND user_id = ?",
            (org_id, user_id),
        )
        return int(rows[0]["n"])

    def export_user(self, org_id: str, user_id: str) -> dict[str, Any]:
        """导出某用户的全部事实与会话摘要，供"数据可导出/可删除"验收使用。"""
        fact_rows = self.db.query(
            """
            SELECT key, value, scope, source_run_id, source_seq, confidence, tags
            FROM memory_facts WHERE org_id = ? AND user_id = ? ORDER BY key
            """,
            (org_id, user_id),
        )
        episode_rows = self.db.query(
            """
            SELECT run_id, summary, at FROM memory_episodes
            WHERE org_id = ? AND user_id = ? ORDER BY at DESC
            """,
            (org_id, user_id),
        )
        return {
            "facts": [fact.as_dict() for fact in map(_fact_from_row, fact_rows)],
            "episodes": [dict(row) for row in episode_rows],
        }


#: 最小验收（docs/04）：
#:   - 同一用户第二次提交相似任务，回忆里出现第一次的结论；
#:   - 删除某条记忆后，下个 run 不再使用它（且审计里能看到"用了哪条"）；
#:   - 用户 A 的记忆在用户 B 的 run 里**检索不到**（用测试断言，不靠自觉）。

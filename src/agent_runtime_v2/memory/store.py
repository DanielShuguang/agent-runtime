"""长期记忆存储（骨架）。

三条设计约束：
1. **每条记忆必须可溯源**到 ``run_id`` + ``seq``（否则评测时无法判断"是不是这条记忆导致的错误"）。
2. **写入只发生在 durable 回调里**（与审计同一位置），保证重放时不重复写记忆。
3. **跨租户不可见**：所有查询强制带 ``org_id``/``user_id``，没有"查全部"的接口。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol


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


#: TODO(M6): ``SqliteMemoryStore`` 用 :data:`SQLITE_DDL` 落地。
#:
#: 最小验收（docs/04）：
#:   - 同一用户第二次提交相似任务，回忆里出现第一次的结论；
#:   - 删除某条记忆后，下个 run 不再使用它（且审计里能看到"用了哪条"）；
#:   - 用户 A 的记忆在用户 B 的 run 里**检索不到**（用测试断言，不靠自觉）。

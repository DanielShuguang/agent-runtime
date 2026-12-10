"""记忆层：最小可用实现（M6）。

刻意**不上向量库**：第 3 条需求的验收标准是"说得清来源"，不是"召回率高"。
先做事实表 + 会话摘要，按 ``(org_id, user_id)`` 分区；向量检索留到有真实召回率瓶颈再上。
"""

from .store import SQLITE_DDL, Fact, MemoryStore

__all__ = ["SQLITE_DDL", "Fact", "MemoryStore"]

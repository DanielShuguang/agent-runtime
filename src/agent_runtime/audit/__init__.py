"""审计层：append-only 账本。**只依赖 domain**。

职责边界（见 ADR-006）：
- 它记录**业务事实**（谁批准了什么、这一步发出去了没有）；
- 它**不**决定流程是否继续（那是 runtime 的事）；
- 它是"审计真相"，与 Restate 的"执行真相"单向派生，绝不双向同步。
"""

from .ledger import SQLITE_DDL, InMemoryLedger, Ledger, LedgerError

__all__ = ["SQLITE_DDL", "InMemoryLedger", "Ledger", "LedgerError"]

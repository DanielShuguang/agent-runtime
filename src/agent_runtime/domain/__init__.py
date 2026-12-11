"""领域层：纯数据与纯函数，**零 IO**。

约束（见 docs/01）：本包不得 import 数据库、网络、restate 或任何带副作用的库。
这样 ``fold(events) -> RunState`` 才能在任意机器、任意时间重算出同一结果，
评测（第 6 条需求）与崩溃恢复都依赖这一点。
"""

from .events import Event, EventType, make_event
from .state import ApprovalState, RunState, StepState, fold

__all__ = [
    "ApprovalState",
    "Event",
    "EventType",
    "RunState",
    "StepState",
    "fold",
    "make_event",
]

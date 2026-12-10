"""评测层：把"换模型/换 harness"变成可比的数。

第 6 条需求最容易做自欺欺人，见 ``docs/05-benchmark.md``。这里是它的代码骨架。
"""

from .runner import HarnessAdapter, RunResult, Task, compare
from .scorers import Scorer, exact_match, llm_judge, rule_check

__all__ = [
    "HarnessAdapter",
    "RunResult",
    "Scorer",
    "Task",
    "compare",
    "exact_match",
    "llm_judge",
    "rule_check",
]

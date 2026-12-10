"""打分器：三类，优先用便宜且确定的那类。

原则：**能精确匹配就不上规则，能上规则就不上 LLM judge**。
LLM judge 本身有模型版本漂移，用它打分再去比较模型能力，是循环论证——报告里必须标注。
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, Protocol


class Scorer(Protocol):
    def __call__(self, task: Mapping[str, Any], output: Mapping[str, Any]) -> float: ...


def exact_match(expected_key: str = "answer") -> Scorer:
    """精确匹配：期望值与输出完全一致得 1，否则 0。"""

    def score(task: Mapping[str, Any], output: Mapping[str, Any]) -> float:
        return 1.0 if task.get(expected_key) == output.get(expected_key) else 0.0

    return score


def rule_check(patterns: tuple[str, ...] = (), *, forbid: tuple[str, ...] = ()) -> Scorer:
    """规则检查：字符串里必须出现全部 ``patterns``，且不得出现任何 ``forbid``。"""

    def score(task: Mapping[str, Any], output: Mapping[str, Any]) -> float:
        text = str(output.get("answer", ""))
        if any(re.search(p, text) for p in forbid):
            return 0.0
        hits = sum(1 for p in patterns if re.search(p, text))
        return hits / len(patterns) if patterns else 1.0

    return score


def llm_judge(rubric: str = "", *, model: str = "judge-model") -> Scorer:
    """LLM 打分（TODO(M7)）。

    实现要点：
      - 固定 judge 模型版本，写进报告（否则跨月不可比）；
      - 输出必须是结构化分数 + 理由，理由落审计；
      - 抽样人工复核 10%，把"judge 与人的一致率"也作为报告的一部分。
    """

    def score(task: Mapping[str, Any], output: Mapping[str, Any]) -> float:
        raise NotImplementedError("M7：LLM judge 待实现")

    return score

"""打分器：三类，优先用便宜且确定的那类。

原则：**能精确匹配就不上规则，能上规则就不上 LLM judge**。
LLM judge 本身有模型版本漂移，用它打分再去比较模型能力，是循环论证——报告里必须标注。
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Protocol


class Scorer(Protocol):
    def __call__(self, task: Mapping[str, Any], output: Mapping[str, Any]) -> float: ...


Judge = Callable[[str, str], float]


def exact_match(expected_key: str = "answer") -> Scorer:
    """精确匹配：期望值与输出完全一致得 1，否则 0。"""

    def score(task: Mapping[str, Any], output: Mapping[str, Any]) -> float:
        # 缺键不能判满分：{} 与 {} 的 get() 都为 None，会让"没答出来"变成 1 分。
        if expected_key not in output:
            return 0.0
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


def llm_judge(
    rubric: str = "",
    *,
    model: str = "judge-model",
    judge: Judge | None = None,
) -> Scorer:
    """LLM 打分：把 ``(rubric, answer)`` 交给固定的 judge 回调，并 clamp 到 [0, 1]。

    judge 必须显式配置，否则在构造期就报错——评测里"没有打分器"不能静默变成 0 分。
    ``rubric`` 与 ``model`` 记在闭包的 ``meta`` 属性上，报告可直接引用。
    """

    if judge is None:
        raise ValueError("未配置 judge：llm_judge 需要 judge(rubric, answer) 可调用对象")

    def score(task: Mapping[str, Any], output: Mapping[str, Any]) -> float:
        raw = float(judge(rubric, str(output.get("answer", ""))))
        return max(0.0, min(1.0, raw))

    score.meta = {"rubric": rubric, "model": model}  # type: ignore[attr-defined]
    return score


def composite(*scorers: Scorer, weights: Sequence[float] | None = None) -> Scorer:
    """多个打分器加权平均；``weights`` 缺省时等权。"""

    if not scorers:
        raise ValueError("composite 至少需要一个打分器")
    if weights is None:
        weights = (1.0,) * len(scorers)
    if len(weights) != len(scorers):
        raise ValueError("weights 长度必须与打分器数量一致")
    weight_tuple = tuple(float(weight) for weight in weights)
    total = sum(weight_tuple)
    if total == 0:
        raise ValueError("weights 之和不能为 0")

    def score(task: Mapping[str, Any], output: Mapping[str, Any]) -> float:
        parts = (
            weight * scorer(task, output)
            for weight, scorer in zip(weight_tuple, scorers, strict=True)
        )
        return sum(parts) / total

    return score


def score_task(spec: Mapping[str, Any], output: Mapping[str, Any]) -> float:
    """按任务自带的评分描述执行打分。

    支持三种 ``spec["type"]``：

    - ``exact``：``{"key": "answer", "value": ...}``；期望值也可写作
      ``expected`` 或 ``answer``；
    - ``rule``：``{"patterns": [...], "forbid": [...]}``；
    - ``judge``：``{"rubric": ..., "judge": callable, "model": ...}``。
    """

    kind = spec.get("type")
    if kind is None:
        # 随包数据集（eval/datasets.py）只写 answer/patterns/rubric，不带 type；
        # 这里按字段推断，避免"文档说可直接 score_task、实际第一条就报未知类型"。
        if "rubric" in spec:
            kind = "judge"
        elif "patterns" in spec or "forbid" in spec:
            kind = "rule"
        elif any(key in spec for key in ("value", "expected", "answer")):
            kind = "exact"
    if kind == "exact":
        key = str(spec.get("key", "answer"))
        if "value" in spec:
            expected = spec["value"]
        elif "expected" in spec:
            expected = spec["expected"]
        elif "answer" in spec:
            expected = spec["answer"]
        else:
            raise ValueError("exact 打分缺少期望值（value/expected/answer）")
        return exact_match(key)({key: expected}, output)
    if kind == "rule":
        patterns = tuple(spec.get("patterns", ()))
        forbid = tuple(spec.get("forbid", ()))
        return rule_check(patterns, forbid=forbid)(spec, output)
    if kind == "judge":
        return llm_judge(
            str(spec.get("rubric", "")),
            model=str(spec.get("model", "judge-model")),
            judge=spec.get("judge"),
        )(spec, output)
    raise ValueError(f"未知打分类型: {kind!r}")

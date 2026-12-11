"""单步执行：参数解析 → durable 意图 → 工具调用 → durable 结果 → 审计。

三段 durable 的位置是刻意的（docs/02 §3.5）：
``intent`` 与 ``result`` 必须在 ``ctx.run`` 里，这样崩溃重放时不会重复写审计；
``call`` 单独一个 durable 段，这样工具真的只执行一次（失败重试由网关之外的重试策略负责，
本实现选择"失败即失败"，把重试留给上层 planner，避免自动重试放大副作用）。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from ..audit.durable import WorkerCrash
from ..audit.ledger import Ledger
from ..domain.events import EventType
from ..tools.gateway import Gateway, call_key
from .planner import Step
from .recording import record_once


class StepError(RuntimeError):
    """单步失败。带上 step_id，便于报告与 UI 定位。"""

    def __init__(self, step_id: str, message: str) -> None:
        super().__init__(f"步骤 {step_id} 失败：{message}")
        self.step_id = step_id


@dataclass(slots=True)
class StepOutcome:
    """一步的结果。``replayed`` 表示没有真的执行（durable 日志命中或步骤已完成）。"""

    step_id: str
    ok: bool
    result: Any = None
    replayed: bool = False
    detail: dict[str, Any] = field(default_factory=dict)


def resolve_args(value: Any, results: Mapping[str, Any]) -> Any:
    """把 ``{"$from": "s1", "path": "items.0.url"}`` 解析成上一步结果里的值。

    只支持这两个键，故意不做模板语言——模板语言会长成第二门 DSL，
    而这一步的全部需求就是"把上一步的某个字段传下去"。
    """
    if isinstance(value, Mapping):
        if "$from" in value:
            source = str(value["$from"])
            if source not in results:
                raise StepError(source, f"引用了尚未完成的步骤结果：{source}")
            node: Any = results[source]
            path = str(value.get("path", "")).strip()
            if path:
                for part in path.split("."):
                    if isinstance(node, list):
                        try:
                            node = node[int(part)]
                        except (ValueError, IndexError) as exc:
                            raise StepError(source, f"路径 {path!r} 越界：{part}") from exc
                    elif isinstance(node, Mapping):
                        if part not in node:
                            raise StepError(source, f"路径 {path!r} 不存在：{part}")
                        node = node[part]
                    else:
                        raise StepError(source, f"路径 {path!r} 无法继续：{type(node).__name__}")
            return node
        return {key: resolve_args(item, results) for key, item in value.items()}
    if isinstance(value, list):
        return [resolve_args(item, results) for item in value]
    return value


def args_digest(args: Mapping[str, Any]) -> str:
    """参数摘要：进审计的是摘要而不是原文，避免把用户数据写进账本。"""
    canonical = json.dumps(args, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


async def execute_step(
    ctx: Any,
    step: Step,
    *,
    run_id: str,
    ledger: Ledger,
    gateway: Gateway,
    results: Mapping[str, Any] | None = None,
) -> StepOutcome:
    """执行一步并返回结果。失败时先记 ``step.failed`` 再抛出 :class:`StepError`。"""
    results = dict(results or {})
    if step.kind == "finalize":
        payload = {"step_id": step.step_id, "final": True}
        record_once(ledger, run_id, EventType.STEP_COMPLETED, payload, match={"step_id": step.step_id})
        return StepOutcome(step.step_id, True, {"final": True})

    if not step.tool:
        raise StepError(step.step_id, "tool 步骤缺少 tool 名称")

    try:
        args = resolve_args(step.args, results)
        key = call_key(run_id, step.step_id, step.tool, args)
        digest = args_digest(args)

        await ctx.run(
            f"intent:{step.step_id}",
            lambda: record_once(
                ledger,
                run_id,
                EventType.TOOL_INTENT,
                {
                    "step_id": step.step_id,
                    "tool": step.tool,
                    "call_key": key,
                    "args_digest": digest,
                },
                match={"step_id": step.step_id},
            ),
        )
        result = await ctx.run(
            f"call:{step.step_id}",
            gateway.invoke,
            step.tool,
            args,
            idempotency_key=key,
        )
        await ctx.run(
            f"result:{step.step_id}",
            lambda: record_once(
                ledger,
                run_id,
                EventType.TOOL_RESULT,
                {"step_id": step.step_id, "call_key": key, "result": result},
                match={"step_id": step.step_id},
            ),
        )
        record_once(
            ledger,
            run_id,
            EventType.STEP_COMPLETED,
            {"step_id": step.step_id, "call_key": key, "result": result},
            match={"step_id": step.step_id},
        )
        return StepOutcome(step.step_id, True, result)
    except WorkerCrash:
        # 模拟进程死亡：**不能**记 step.failed（进程已经没了），原样上抛给编排层。
        raise
    except Exception as exc:
        record_once(
            ledger,
            run_id,
            EventType.STEP_FAILED,
            {
                "step_id": step.step_id,
                "error": str(exc)[:2000],
                "error_type": type(exc).__name__,
            },
            match={"step_id": step.step_id},
        )
        raise StepError(step.step_id, str(exc)) from exc

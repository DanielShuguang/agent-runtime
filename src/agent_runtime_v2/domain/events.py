"""事件定义、规范化与哈希链。**纯函数，零 IO。**

一条事件回答三件事：谁（``actor``）、什么时候（``at``）、发生了什么（``type`` + ``payload``），
并通过 ``prev_digest`` / ``digest`` 串成不可悄然补写的链。

规格见 ``docs/02-event-model.md``；不变量 I1–I8 由 ``fold`` 与 ``audit.ledger`` 共同保证。

[carried from v1] 语义沿用 ``agent_runtime/domain/events.py``，删去了心跳与检查点类事件。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

#: 链的起点。第一条事件的 ``prev_digest`` 必须等于它。
GENESIS = "sha256:" + "0" * 64


class EventType:
    """事件类型常量。终止事件三选一，出现后不得再追加（I6）。"""

    RUN_CREATED = "run.created"
    RUN_CLAIMED = "run.claimed"
    PLAN_READY = "plan.ready"
    PLAN_REVISED = "plan.revised"
    STEP_STARTED = "step.started"
    TOOL_INTENT = "tool.intent"
    TOOL_RESULT = "tool.result"
    STEP_COMPLETED = "step.completed"
    STEP_FAILED = "step.failed"
    APPROVAL_REQUESTED = "approval.requested"
    APPROVAL_RESOLVED = "approval.resolved"
    BUDGET_EXCEEDED = "budget.exceeded"
    RUN_COMPLETED = "run.completed"
    RUN_FAILED = "run.failed"
    RUN_CANCELLED = "run.cancelled"

    TERMINAL = frozenset({RUN_COMPLETED, RUN_FAILED, RUN_CANCELLED})

    ALL = (
        RUN_CREATED,
        RUN_CLAIMED,
        PLAN_READY,
        PLAN_REVISED,
        STEP_STARTED,
        TOOL_INTENT,
        TOOL_RESULT,
        STEP_COMPLETED,
        STEP_FAILED,
        APPROVAL_REQUESTED,
        APPROVAL_RESOLVED,
        BUDGET_EXCEEDED,
        RUN_COMPLETED,
        RUN_FAILED,
        RUN_CANCELLED,
    )


class InvariantError(RuntimeError):
    """事件流违反了 ``docs/02`` 中的不变量。**不可恢复**，必须中止该 run 并告警。"""


def utcnow_iso() -> str:
    """毫秒精度的 UTC ISO8601，例如 ``2026-12-10T14:03:00.000Z``。"""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.") + (
        f"{datetime.now(UTC).microsecond // 1000:03d}Z"
    )


def canonical(obj: Any) -> str:
    """稳定序列化：键序无关、无多余空白、UTF-8 不转义。

    幂等键与摘要都依赖它，因此**任何参数变化都必须在这里体现**（见 ADR-003）。
    """
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def compute_digest(
    *,
    prev_digest: str,
    seq: int,
    run_id: str,
    etype: str,
    at: str,
    actor: str,
    payload: Mapping[str, Any],
) -> str:
    """``digest = sha256(canonical(prev_digest, seq, run_id, type, at, actor, payload))``（I3）。"""
    body = canonical(
        {
            "prev_digest": prev_digest,
            "seq": seq,
            "run_id": run_id,
            "type": etype,
            "at": at,
            "actor": actor,
            "payload": payload,
        }
    )
    return "sha256:" + hashlib.sha256(body.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class Event:
    """不可变事件。``seq`` 在单个 run 内从 1 连续递增（I1）。"""

    run_id: str
    seq: int
    type: str
    at: str
    actor: str
    payload: Mapping[str, Any] = field(default_factory=dict)
    prev_digest: str = GENESIS
    digest: str = ""

    def __post_init__(self) -> None:
        if self.seq < 1:
            raise InvariantError(f"seq 必须 >= 1，实际 {self.seq}")
        if self.type not in EventType.ALL:
            raise InvariantError(f"未知事件类型: {self.type}")
        if not self.actor:
            raise InvariantError("actor 不能为空：账本必须能回答'谁做的'")

    def recompute(self) -> str:
        """按当前内容重算摘要，用于链校验（不落库、不改对象）。"""
        return compute_digest(
            prev_digest=self.prev_digest,
            seq=self.seq,
            run_id=self.run_id,
            etype=self.type,
            at=self.at,
            actor=self.actor,
            payload=dict(self.payload),
        )

    def verify(self) -> None:
        if self.digest != self.recompute():
            raise InvariantError(f"{self.run_id}#{self.seq} 摘要不匹配，账本可能被改写")

    def to_record(self) -> dict[str, Any]:
        """转为存储记录（纯转换，不做 IO）。"""
        return {
            "run_id": self.run_id,
            "seq": self.seq,
            "type": self.type,
            "at": self.at,
            "actor": self.actor,
            "payload": dict(self.payload),
            "prev_digest": self.prev_digest,
            "digest": self.digest,
        }


def make_event(
    *,
    run_id: str,
    seq: int,
    etype: str,
    payload: Mapping[str, Any] | None = None,
    actor: str = "system",
    prev_digest: str = GENESIS,
    at: str | None = None,
) -> Event:
    """构造事件并计算摘要。``seq`` 由调用方（ledger 事务内）分配，必须是确定性的。"""
    payload = dict(payload or {})
    stamp = at or utcnow_iso()
    return Event(
        run_id=run_id,
        seq=seq,
        type=etype,
        at=stamp,
        actor=actor,
        payload=payload,
        prev_digest=prev_digest,
        digest=compute_digest(
            prev_digest=prev_digest,
            seq=seq,
            run_id=run_id,
            etype=etype,
            at=stamp,
            actor=actor,
            payload=payload,
        ),
    )

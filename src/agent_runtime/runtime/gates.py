"""审批闸门：durable promise + signal。

要点（docs/03 第四个映射）：
- 挂起期间**不占 worker、不烧算力**，等三天也不花钱；
- 超时必须有出口（默认拒绝），不能无限悬挂——这是第 1 条需求"跑得久"的反面要求；
- 放行/拒绝都要落审计，且 ``approval.resolved`` 必须对应一条未决的 ``approval.requested``（I7）。

身份校验在信号写入端（``LocalRuntime.approve``）做：只有同 org、角色 ≥ operator 的人
能写信号。闸门这边只信信号里的 ``by``，因为信号已经过校验——把校验集中在一个入口，
比在读写两端各做一次更难绕开。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..audit.durable import Suspended
from ..audit.ledger import Ledger
from ..domain.events import EventType
from .recording import record_once

#: 审批信号名。durable promise 用它取信号，approve 用它写信号。
APPROVAL_SIGNAL = "approve:{step_id}"


async def await_approval(
    ctx: Any,
    *,
    run_id: str,
    ledger: Ledger,
    step_id: str,
    action: str,
    risk: str = "medium",
    timeout_s: float = 24 * 60 * 60,
) -> bool:
    """挂起等待人工放行。返回 ``True`` 表示批准；超时按拒绝处理。

    首次调用会写 ``approval.requested``；恢复时若账本里已有结论，直接返回，不再等。
    """
    state = ledger.state(run_id)
    approval = state.approvals.get(step_id)
    if approval is not None and approval.decision:
        return approval.decision == "approved"

    if approval is None:
        record_once(
            ledger,
            run_id,
            EventType.APPROVAL_REQUESTED,
            {"step_id": step_id, "action": action, "risk": risk},
            match={"step_id": step_id},
        )

    try:
        payload = await ctx.promise(APPROVAL_SIGNAL.format(step_id=step_id), timeout_s)
    except TimeoutError:
        record_once(
            ledger,
            run_id,
            EventType.APPROVAL_RESOLVED,
            {
                "step_id": step_id,
                "decision": "rejected",
                "by": "timeout",
                "note": f"超过 {int(timeout_s)} 秒未审批，自动拒绝",
            },
            match={"step_id": step_id},
        )
        return False
    except Suspended:
        raise

    decision = "rejected"
    if isinstance(payload, Mapping) and payload.get("decision") == "approved":
        decision = "approved"
    by = "unknown"
    note = ""
    if isinstance(payload, Mapping):
        by = str(payload.get("by", "unknown"))
        note = str(payload.get("note", ""))
    record_once(
        ledger,
        run_id,
        EventType.APPROVAL_RESOLVED,
        {"step_id": step_id, "decision": decision, "by": by, "note": note},
        match={"step_id": step_id},
    )
    return decision == "approved"

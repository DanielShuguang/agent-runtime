"""审批闸门：durable promise + signal。

要点（docs/03 第四个映射）：
- 挂起期间**不占 worker、不烧算力**，等三天也不花钱；
- 超时必须有出口（默认拒绝），不能无限悬挂——这是第 1 条需求"跑得久"的反面要求；
- 放行/拒绝都要落审计，且 ``approval.resolved`` 必须对应一条未决的 ``approval.requested``（I7）。
"""

from __future__ import annotations

from typing import Any


async def await_approval(
    ctx: Any,
    *,
    step_id: str,
    action: str,
    risk: str = "medium",
    timeout_s: int = 24 * 60 * 60,
) -> bool:
    """挂起等待人工放行。返回 ``True`` 表示批准。

    TODO(S4) 实现骨架::

        ledger.append(run_id, EventType.APPROVAL_REQUESTED, {...})
        try:
            decision = await ctx.promise("approve:" + step_id, timeout=timeout_s)
        except TimeoutError:
            ledger.append(run_id, EventType.APPROVAL_RESOLVED,
                          {"decision": "rejected", "by": "timeout", "note": "超时自动拒绝"})
            return False
        ledger.append(run_id, EventType.APPROVAL_RESOLVED, decision)
        return decision["decision"] == "approved"

    TODO(S4): 审批人身份校验（``by`` 必须是该 org 内有该工具权限的用户，见 M5）。
    """
    raise NotImplementedError("S4：审批闸门待实现")

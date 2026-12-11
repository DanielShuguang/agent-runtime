"""审计事件"至多追加一次"的辅助函数。

为什么需要它：durable 步骤重放时，``ctx.run`` 里的 action 不会再执行，但**外层**的
``ledger.append`` 不是 durable 的——进程在 append 之后、记录完成之前崩溃，恢复后会再 append
一次，账本里就出现两条 ``run.completed``。这个函数在追加前先对比投影，保证重复调用无副作用。

它只保证同一类事件里"匹配键相同的那一条"不重复；完全不同的事件（比如不同 step 的
tool.result）正常追加。幂等键是审计层自己的事，不依赖 Restate 的 journal——两个真相分离。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..audit.ledger import Ledger
from ..domain.events import Event


def find_matching(
    ledger: Ledger,
    run_id: str,
    etype: str,
    match: Mapping[str, Any] | None = None,
) -> Event | None:
    """返回同类型、且 payload 包含 ``match`` 所有键值的那条事件（取最后一条）。"""
    for event in reversed(ledger.read(run_id)):
        if event.type != etype:
            continue
        if not match:
            return event
        payload = event.payload or {}
        if all(payload.get(key) == value for key, value in match.items()):
            return event
    return None


def record_once(
    ledger: Ledger,
    run_id: str,
    etype: str,
    payload: Mapping[str, Any] | None = None,
    *,
    match: Mapping[str, Any] | None = None,
    actor: str = "system",
) -> Event:
    """幂等追加：已有匹配事件就返回旧的，否则追加新事件。"""
    existing = find_matching(ledger, run_id, etype, match)
    if existing is not None:
        return existing
    return ledger.append(run_id, etype, payload, actor=actor)

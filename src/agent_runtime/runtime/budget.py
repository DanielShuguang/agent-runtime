"""运行时长预算：把信封里的 ``max_run_seconds`` 变成可执行的熔断。

设计取舍：
- 判定只看**账本里第一条事件的 ``at``**（run.created），不依赖进程内计时器：
  崩溃恢复、Restate 重放、另起进程继续跑，都用同一个起点。
- 超限时先写 ``budget.exceeded`` 再写 ``run.failed``：保留“为什么停”的证据，
  而不是只看到一个终止状态。
- 判定函数保持纯读取，写入动作留给调用方（本地编排与 Restate 编排各写一处）。
"""

from __future__ import annotations

from datetime import UTC, datetime

BUDGET_REASON = "run_seconds"


def now_utc() -> datetime:
    """当前 UTC 时间；测试可通过 monkeypatch 本函数模拟长任务。"""
    return datetime.now(UTC)


def _parse_at(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def elapsed_seconds(ledger: object, run_id: str, *, now: datetime | None = None) -> float | None:
    """返回 run 已运行秒数；没有 run.created 时返回 ``None``。"""
    try:
        events = ledger.read(run_id)  # type: ignore[attr-defined]
    except (KeyError, AttributeError):
        return None
    if not events:
        return None
    started = _parse_at(events[0].at)
    if started is None:
        return None
    return max(0.0, ((now or now_utc()) - started).total_seconds())


def budget_payload(
    ledger: object, run_id: str, max_seconds: int, *, now: datetime | None = None
) -> dict[str, object] | None:
    """超过预算时返回 ``budget.exceeded`` 的 payload，否则返回 ``None``。"""
    if max_seconds <= 0:
        return None
    used = elapsed_seconds(ledger, run_id, now=now)
    if used is None or used <= max_seconds:
        return None
    return {
        "reason": BUDGET_REASON,
        "limit": max_seconds,
        "elapsed": round(used, 3),
        "message": f"运行时长 {used:.0f} 秒超过信封上限 {max_seconds} 秒，任务已终止",
    }

# 02 · 事件模型与不变量

> 状态：**契约已定，实现待填**。本文件是 `domain/events.py`、`domain/state.py`、`audit/ledger.py` 的规格。
> v1 已实现过一版（`E:\workspace\full-stack\agent-runtime\agent_runtime\domain\events.py`），v2 沿用其语义、精简其字段。

## 为什么要有这套账本

它回答三个问题，且**只能**由它回答：

1. **这一步发出去没有？** —— `tool.intent` 存在而 `tool.result` 不存在 ⇒ 可能发出去了，恢复时必须先对账。
2. **这次执行是第几次接管？** —— `run.claimed` 里的 `fence` 单调递增。
3. **谁批准了什么？** —— `approval.requested` / `approval.resolved` 成对出现，且带 `actor`。

## 事件类型

| 类型 | 何时写 | 关键 payload |
|---|---|---|
| `run.created` | 任务提交 | `task`, `user_id`, `org_id`, `budget` |
| `run.claimed` | 一次执行体接管 | `fence`（单调递增）, `owner` |
| `plan.ready` | planner 产出计划 | `plan`（steps 数组）, `model`, `harness` |
| `plan.revised` | 计划被修改 | `plan`, `reason`, `by` |
| `step.started` | 开始某一步 | `step_id`, `kind` |
| `tool.intent` | **调用前**记录意图 | `call_key`, `step_id`, `tool`, `args_digest` |
| `tool.result` | **调用后**记录结果 | `call_key`, `step_id`, `ok`, `result_digest`, `replayed_from_cache` |
| `step.completed` | 单步完成 | `step_id`, `duration_ms` |
| `step.failed` | 单步失败 | `step_id`, `error`, `will_retry` |
| `approval.requested` | 需要人工放行 | `step_id`, `action`, `risk`, `requested_by` |
| `approval.resolved` | 放行/拒绝 | `step_id`, `decision`, `by`, `note` |
| `budget.exceeded` | 超预算 | `kind`, `limit`, `actual` |
| `run.completed` | 收尾 | `steps_total`, `tool_calls`, `outcome` |
| `run.failed` | 失败终止 | `error`, `last_step` |

> 终止事件三选一：`run.completed` / `run.failed` / `run.cancelled`，出现即终态，之后不允许再追加。
> **骨架阶段先实现这张表的前 8 种**，审批与预算类在 S4 接入。

## 不变量（违反即 `InvariantError`，测试必须覆盖）

| # | 不变量 |
|---|---|
| I1 | 同一 `run_id` 下 `seq` 从 1 连续递增，无空洞 |
| I2 | `prev_digest` 等于上一条的 `digest`；首条的 `prev_digest` 为 `GENESIS` |
| I3 | `digest = sha256(canonical(prev_digest, seq, run_id, type, at, actor, payload))` |
| I4 | `tool.result` 的 `call_key` 必须已存在于某条 `tool.intent` |
| I5 | 同一 `call_key` 最多一条 `tool.result` |
| I6 | 终态事件之后不得追加任何事件 |
| I7 | `approval.resolved` 必须对应一条未被解决的 `approval.requested` |
| I8 | `fence` 单调递增；`run.claimed` 的 `fence` 必须大于此前所有 fence |

## 恢复判定（折叠后即可回答）

```python
def recovery_decision(state: RunState) -> Decision:
    if state.is_terminal:              return DONE
    if state.orphan_intents:           return RECONCILE_FIRST   # 有意图无结果：先对账
    if state.pending_approval:         return WAIT_FOR_HUMAN    # 挂起，不占算力
    if state.next_step() is not None:  return CONTINUE
    return FINALIZE
```

**`RECONCILE_FIRST` 是关键分支**：不能盲目重放，也不能盲目跳过，必须去问副作用的真实状态
（S2 里先简化成"查幂等表：有没有这个 call_key 的落库记录"）。

## 折叠（fold）的语义

`fold(events) -> RunState` 是**纯函数**：给定同一串事件，任何时间、任何机器上都必须得到相同状态。
这条约束让三件事成立：审计可重算、评测可离线复现、崩溃后状态不依赖内存。

`RunState` 需要暴露的最小面：

```python
@dataclass
class RunState:
    run_id: str
    task: str
    user_id: str
    plan: list[Step] | None
    steps: dict[str, StepState]
    approvals: dict[str, ApprovalState]
    fence: int
    last_seq: int
    status: str                 # queued|running|waiting_approval|completed|failed|cancelled

    @property
    def is_terminal(self) -> bool: ...
    @property
    def orphan_intents(self) -> list[str]: ...   # 有 intent 无 result 的 call_key
    @property
    def pending_approval(self) -> str | None: ...
    def next_step(self) -> Step | None: ...
```

## 与 v1 的差异（有意为之）

| 项 | v1 | v2 | 原因 |
|---|---|---|---|
| 租约事件 | `lease.acquired/renewed/expired` | 只保留 `run.claimed`（带 fence） | 租约机制下沉到 Restate |
| 检查点 | `ckpt.saved` 独立事件 | 由 Restate journal 承担，审计不再记 | 避免两套检查点 |
| 心跳 | `run.heartbeat` 事件 | 改为 Restate 存活探测 + 审计记 `step.started` 间隔 | 心跳不进业务账本 |
| 事件数 | 每步约 5 条 | 每步约 3 条 | 少写一半，链更短、更易读 |

> 减少事件类型的代价是：**丢掉了"租约何时过期"这条时间线**。如果 S2 发现接管过程需要它做诊断，
> 就加回一条 `run.lease_lost`（只记结果，不记心跳）。

## 测试要求（`tests/test_contracts.py`）

- [x] `canonical()` 对同一字典的键序无关、对 float/None 稳定
- [x] `digest` 复算一致；改任一字段则复算不一致
- [ ] I1–I3 的链校验（S2 实现 ledger 后）
- [ ] I4–I5 的幂等校验（S3）
- [ ] I7 的审批配对（S4）

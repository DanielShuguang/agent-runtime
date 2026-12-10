# 01 · 架构

## 分层

```
┌─────────────────────────────────────────────────────────┐
│ 入口层   cli / http api          （提交任务、审批、查询）    │
├─────────────────────────────────────────────────────────┤
│ 编排层   runtime/workflows.py    （Restate workflow/service）│
│          runtime/planner.py      （真模型 planner）          │
├─────────────────────────────────────────────────────────┤
│ 执行层   runtime/steps.py        （单步：包 restate.run）     │
│          runtime/gates.py        （审批闸门：durable promise）│
├─────────────────────────────────────────────────────────┤
│ 能力层   tools/gateway.py        （统一 invoke + 幂等键）      │
│          tools/builtin.py        （web_search / fetch / ...）│
│          tools/mcp.py            （MCP client 适配）         │
├─────────────────────────────────────────────────────────┤
│ 记忆层   memory/store.py         （事实表 + 摘要，按用户分区）  │
├─────────────────────────────────────────────────────────┤
│ 审计层   audit/ledger.py         （write-through 哈希链账本）  │
│          domain/events.py        （事件定义，纯数据）          │
│          domain/state.py         （fold → RunState，纯函数）   │
├─────────────────────────────────────────────────────────┤
│ 底座     Restate                  （journal / 重放 / 定时器）   │
├─────────────────────────────────────────────────────────┤
│ 评测     eval/runner.py          （跨模型 × 跨 harness）      │
│          eval/scorers.py         （精确 / 规则 / LLM-judge）  │
└─────────────────────────────────────────────────────────┘
```

**依赖方向只有向下**：`domain` 不依赖任何东西（纯函数），`audit` 只依赖 `domain`，
`runtime` 依赖 `audit` 与 `tools`，入口层依赖 `runtime`。评测层横向调用入口，不反向依赖内部模块。

## 一次任务的生命周期

```
提交
  └─ HTTP/CLI ──► workflow.run(run_id, task)   ← Restate 分配 run_id，并保证同 run 串行
       │
       ├─ [durable] plan = restate.run("plan", llm.plan)
       │
       ├─ 对每个 step:
       │    ├─ [durable] intent  = restate.run("intent:s3", record_intent)
       │    ├─ [durable] result  = restate.run("call:s3",  gateway.invoke)   ← 副作用只在这里发生一次
       │    ├─ [durable] append  审计事件 tool.result / step.completed
       │    └─ 崩溃 / 重启 → 上面三段全部从 journal 重放，不重新执行
       │
       ├─ 需要审批的 step:
       │    ├─ append approval.requested
       │    ├─ await promise("approve:s4")        ← 挂起，不占 worker、不烧算力
       │    └─ 收到 signal → 继续或终止
       │
       └─ 收尾：append run.completed，写记忆，产出 score 素材
```

## 关键设计点

### 1. 为什么一步要拆成 intent / call / result 三段 durable 调用

只包一层 `restate.run("call:s3")` 是不够的——**重放时你无法区分"调用没发出去"和"发出去了但结果没落盘"**。
把"记录意图"单独做成一个 durable step，重放时就能回答"这一步到底发出去没有"；
再配合网关侧的幂等键，才能做到"发出去的那一次，恰好一次"。

### 2. 为什么审计账本不放进 Restate

Restate journal 是**执行日志**：它记录"这段代码执行到哪了"，格式由 Restate 决定，跨 harness 不可比。
审计账本是**业务事实**：谁、以什么身份、批准了什么，格式由我们决定，是评测时唯一能跨模型/harness 对齐的东西。
两者混在一起，第 6 条需求就废了。详见 `03-restate-mapping.md`。

### 3. 为什么不需要自己实现租约了

Restate 的 Virtual Object / workflow key 天然对同一个 `run_id` 串行化：同一个 run 只有一个执行体在跑。
v1 里手写的 `acquire_lease / renew_lease / force_expire / _assert_lease` 这套 208 行围栏机制，
在 v2 里由底座保证（**但 fence 概念要保留在审计里**，用于回答"这次执行是第几次接管"）。

### 4. 为什么评测层要能替换 harness

`eval/runner.py` 只依赖三个抽象：`submit(task) -> run_id`、`await run_id`、`read_events(run_id)`。
任何 harness（本项目的、LangGraph 的、裸模型的）只要实现这三个接口就能进同一个对比表。
这是第 6 条需求的落地方式。

## 模块职责速查

| 模块 | 职责 | 不该做的事 |
|---|---|---|
| `domain/events.py` | 事件类型、canonical JSON、哈希链 | 不碰数据库、不碰网络 |
| `domain/state.py` | `fold(events) -> RunState` | 不做 IO，不读环境 |
| `audit/ledger.py` | 追加事件、校验链、按 run 重建投影 | 不决定业务是否继续 |
| `runtime/workflows.py` | 一个 run 的控制流 | 不直接调模型/工具 |
| `runtime/steps.py` | 单步执行，包 durable 边界 | 不决定下一步做什么 |
| `runtime/planner.py` | 把任务拆成步骤（真模型） | 不执行步骤 |
| `tools/gateway.py` | 唯一副作用出口 + 幂等 + 白名单 | 不做业务判断 |
| `memory/store.py` | 事实与摘要的存取 | 不做检索排序（一期） |
| `eval/runner.py` | 批量跑任务、收集指标 | 不依赖运行时内部实现 |

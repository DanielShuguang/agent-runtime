# 08 · 从 v1 迁移

> v1 路径：`E:\workspace\full-stack\agent-runtime`（1672 行 Python + SQLite，四个 demo 全绿，13 个测试）。
> 本文件定义哪些代码搬过来、哪些改造、哪些退役。**搬不是复制粘贴，是连同它的测试一起搬。**

## 总原则

1. **语义搬，机制换**：事件模型、折叠、幂等键、哈希链是语义，必须保留；
   数据库落地、租约续期、控制流是机制，可以换。
2. **每搬一个模块，先搬它的测试**。v1 的测试是这个仓库最值钱的资产之一。
3. **搬过来的代码一律改 import 路径并加 `[carried from v1]` 注释**，方便日后溯源。

## 逐文件处置

| v1 文件 | 行数 | 处置 | 落到 v2 | 说明 |
|---|---|---|---|---|
| `agent_runtime/domain/events.py` | 93 | **搬** | `src/agent_runtime_v2/domain/events.py` | 纯函数，只删心跳类事件 |
| `agent_runtime/domain/state.py` | 197 | **搬 + 删** | `src/agent_runtime_v2/domain/state.py` | 删 lease/heartbeat 状态机 |
| `agent_runtime/store/event_store.py` | 208 | **拆** | `src/agent_runtime_v2/audit/ledger.py` | 留 append/verify_chain/read/rebuild；租约三方法退役 |
| `agent_runtime/store/db.py` | 87 | **搬 + 改** | `src/agent_runtime_v2/audit/ledger.py`（存储部分） | 加 `org_id` 维度，接口按 Postgres 设计 |
| `agent_runtime/runtime/tools.py` | 117 | **改造** | `src/agent_runtime_v2/tools/gateway.py` | 加白名单 + 身份 + 调用审计钩子 |
| `agent_runtime/runtime/planner.py` | 118 | **改造** | `src/agent_runtime_v2/runtime/planner.py` | 保留 `ScriptedPlanner` 当测试替身，补 `LLMPlanner` |
| `agent_runtime/runtime/engine.py` | 281 | **退役** | → `runtime/workflows.py` + `runtime/steps.py` | 控制流改由 Restate 表达 |
| `agent_runtime/runtime/faults.py` | 22 | **改造** | `scripts/crash-drill.ps1` + 测试夹具 | 崩溃从"函数内注入"改为"进程外 kill" |
| `agent_runtime/cli.py` | 342 | **重写** | `src/agent_runtime_v2/cli.py`（S3 后） | 命令面收窄到 init/submit/status/approve/verify |

## 语义映射表（v1 → v2）

| v1 机制 | v2 对应 | 迁移时注意 |
|---|---|---|
| `acquire_lease(run_id, owner, ttl)` + fence | Restate 按 key 串行 | fence 仍要写进 `run.claimed`，但不再需要过期逻辑 |
| `_assert_lease` 每次循环校验 | 底座保证 | 删掉，但保留"第几次接管"的审计 |
| `ckpt.saved` 事件 | Restate journal | 审计不再记检查点 |
| `run.heartbeat` 事件 | 底座存活探测 | 删 |
| `tool.intent` → 执行 → `tool.result` | 三个 `restate.run()` | **关键**：append 本身也要 durable |
| `tool_results` 表（缓存） | Restate journal 重放 | 缓存可以退役；但"对账"仍需查副作用表 |
| `side_effects` 表（幂等） | **保留** | Restate 保证不重执行，但外部世界不知道；幂等键仍是对外保险 |

> 最后一行最重要：**Restate 的"恰好一次"只覆盖它自己知道的世界**。
> 对第三方 API 而言，仍需要幂等键 + 副作用表，否则"重放不重执行"只在我们的进程里成立。

## 迁移后的预期规模

| 项 | v1 | v2（预估） |
|---|---|---|
| 总行数 | 1672 | 1800–2300 |
| 搬入 | — | 600–700 |
| 新增 | — | 1200–1600 |
| 退役 | — | 约 500（engine + cli 重写） |

## 验收：迁移完成的定义

1. v1 的 13 个测试全部在新仓库通过（改 import 后）；
2. v1 的四个 demo 场景在新架构下都有等价验证（崩溃恢复、幂等、审批、长任务心跳→改为长任务本身）；
3. `verify_chain()` 在新库上通过；
4. 一份对照文档：同一任务在 v1 与 v2 上的事件数、耗时、代码行数。

## 保留 v1 的理由

不要删 v1。它是**对照组**：答辩时"我第一版自己实现了 X 行围栏，第二版换底座后这 X 行变成 0 行，
但审计语义一行没丢"——这个对比本身就是设计能力的证据。

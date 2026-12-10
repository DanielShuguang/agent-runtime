# ADR-005 · 换 Restate 作为持久化执行底座

**状态**：🟡 Proposed → 待 S1–S3 验证后转 Accepted
**日期**：2026-12-10
**取代**：v1 中手写的 `acquire_lease / renew_lease / force_expire / _assert_lease`（约 208 行）

## 背景

v1 用纯标准库 + SQLite 手写了一套持久化执行：事件表、租约、fence、intent/result 两阶段、幂等表。
四个崩溃场景全绿，证明语义是对的。但有两类成本随规模上升会变贵：

1. **恢复路径的正确性由我们自己保证**：每加一种事件、每改一次折叠，都要重新论证"崩溃在这里会怎样"。
2. **零算力挂起做不到**：审批挂起时仍占着一个 worker 循环，长等待要轮询。

## 选项

| 方案 | 省下的工作 | 代价 |
|---|---|---|
| A 继续自研（v1 路线） | — | M3+M4+M5 约 11–15 人日继续投入，恢复语义自己维护 |
| B Restate | M3 持久化、M4 挂起、M5 恢复大部分 | 引入服务端（WSL）、双真相复杂度、SDK 兼容性未知 |
| C Temporal | 同 B，且更成熟 | 确定性约束与 activity 模型更重，MVP 阶段成本高 |
| D LangGraph | 连 M1/M2/M6 都给 | **会吃掉 harness 边界，第 6 条需求失效** |
| E toren | M3/M4/M5 几乎全给 | TypeScript，v1 的 Python 全部作废；项目年轻 |

按 M0–M9 逐包估算后的总计：自研 33–48 人日；+Restate 27–36；+toren 25–35；+LangGraph 21–29（但第 6 条需求作废）。

## 选择

**B：Restate 作为执行底座，自建审计账本。**

## 理由

1. **省下的正是我们最不该重复造的部分**：journal replay、durable timer、按 key 串行。这三样是
   "执行到哪了"的问题，属于基础设施，自研收益低、出错代价高。
2. **D 被排除是因为它破坏了需求**，不是因为它不好。LangGraph 把模型、循环、状态、trace 一体化，
   这恰好让"换 harness 可比"无法成立。**最快的方案是最差的目标**。
3. **E 被排除是因为沉没成本方向反了**：把已验证的 1672 行 Python 换成 TS，净省人日只有个位数。
4. **Restate 不绑架 harness**：它是执行层，模型和循环逻辑仍在我们的代码里。

## 代价（必须承认的三条）

1. **两个真相**：journal 与审计表并存，必须严守单向派生（`journal → audit`），见 ADR-006。
2. **平台绑定**：`runtime/workflows.py` 里会写满 Restate 的装饰器。缓解：**只有这一个文件允许 import restate**。
3. **本机限制**：Restate 无 Windows 二进制，靠 WSL 跑；SDK 与 Python 3.14 的兼容性未验证。

## B 方案（验证失败时的退路）

若 S1–S3 任一验收不通过，回退为：

- 保留 v1 的 `store/event_store.py` 作为审计 + 持久化（迁入 `audit/ledger.py`）；
- 保留 v1 的 `runtime/engine.py` 作为控制流（迁入 `runtime/workflows.py`，接口不变）；
- **只抄 Restate 的四个设计**：journal 式重放、按 key 串行（用 run 级互斥锁替代）、
  durable timer（用 `next_wake_at` 列 + 轮询替代）、"append 也是 durable step"（写成幂等 append）。

这样即便底座换不了，架构文档与接口都不用改——这是把 Restate 当**参考实现**而不是依赖的价值。

## 验证方式（S1–S3）

| 步 | 验收 | 失败即触发 B 方案 |
|---|---|---|
| S1 | WSL 起服务 + Windows 侧 hello 服务注册成功 | 起不来 |
| S2 | `kill -9` worker 后重启，同一 `restate.run` 不重复执行 | 重复执行/无法重放 |
| S3 | 审计事件在崩溃前后恰好各一次，`verify_chain` 通过 | 双写不一致且无法修复 |

## 参考

- [Restate 官方站](https://restate.dev/)（durable runtime，单二进制，<10ms durable action 开销）
- [Restate 面向 Agent 的集成](https://docs.restate.dev/ai)
- 同类对照：[toren](https://github.com/toren-run/toren/)（durable agent runtime，kill matrix 测试法值得抄）、
  [DBOS](https://www.dbos.dev/compare)（database-native）

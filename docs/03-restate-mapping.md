# 03 · Restate 映射与"两个真相"

> 这是本项目最重要的一个决策文档。违反它的规则，"中断恢复"和"Benchmark"两条需求会同时失效。

## 四个映射

| 我们要的 | Restate 的对应物 | 我们要额外做的 |
|---|---|---|
| 每次调用完成后立刻落盘，重放不重执行 | `restate.run("key", fn)` | key 必须**确定性**（不能含时间戳、UUID） |
| 同一 run 只有一个执行体（防脑裂） | Virtual Object / workflow 按 key 串行 | 把 `fence` 写进审计，回答"第几次接管" |
| 审批挂起，不占算力 | durable promise + signal | 审批对象化（谁、什么权限、期限） |
| 长等待/定时器不占 worker | durable timer | 超时未批准要有明确出口（拒绝而非悬挂） |

Restate 解决的是**"执行到哪了"**；它不解决**"这一步该不该做、谁允许的"**。

## 两个真相，各自管什么

```
                 ┌──────────────────────────────┐
   执行真相 ────► │ Restate journal（自有格式）    │ → 重放、恢复、去重
                 └──────────────────────────────┘
                 ┌──────────────────────────────┐
   审计真相 ────► │ audit 库（事件表 + 哈希链）    │ → 审批留痕、跨 harness 归一、评测素材
                 └──────────────────────────────┘
```

**规则（四条，违反即 bug）**：

1. Restate journal 是**执行权威**：某段代码跑没跑过，只信它。
2. 审计库是**事实权威**：发生过什么业务事件，只信它。
3. 审计事件**只在 durable 回调里 append**，绝不在普通业务路径里写第二遍。
4. 两库之间**不做双向同步**，只做单向派生：审计事件可以缺（例如崩溃在 append 之前），
   但**不允许审计表里出现 journal 里没有的执行**。对账方向永远是 `journal → audit`。

## ⚠️ 双写陷阱

最自然的写法是这样的，**它是错的**：

```python
# ❌ 错误：两个副作用，中间崩溃就永久不一致
async def step(...):
    ledger.append("tool.result", ...)          # 写审计
    await restate.run("call", gateway.invoke)  # 调工具
```

崩溃在两者之间 ⇒ 审计说"调过了"，实际没调；或者反过来，调了但审计没有。
正确形态是**把 append 本身变成一个 durable step**，让 Restate 保证它恰好执行一次：

```python
# ✅ 正确：append 是 durable 的，重放时不会重复追加
async def step(ctx, s):
    await ctx.run("intent:" + s.id, lambda: ledger.append("tool.intent", ...))
    result = await ctx.run("call:" + s.id, lambda: gateway.invoke(...))
    await ctx.run("result:" + s.id, lambda: ledger.append("tool.result", ...))
```

注意 `lambda` 里不要捕获可变状态——重放时会用**当时的**闭包重新执行，捕获了内存里的变量就会漂移。
参数一律从 `ctx` 或不可变快照里取。

## 审计表要不要保留哈希链

**要。** 理由不是防篡改（单实例没必要），而是：

- 它是"这条账本没有被中间人补写"的可验证证据，评测里可以直接当断言用；
- 链断裂能立刻定位到"哪一次 append 丢了"，这是双写问题的唯一可靠探针。

代价：每次 append 多一次哈希计算（可忽略）。保留 v1 的实现即可。

## 从 v1 搬什么、退什么

| v1 组件 | v2 处置 | 说明 |
|---|---|---|
| `domain/events.py`（93 行） | **搬**，精简事件类型 | 纯函数，无依赖 |
| `domain/state.py`（197 行） | **搬**，删租约/心跳相关状态 | 折叠逻辑仍然是我们自己的 |
| `store/event_store.py`（208 行） | **拆**：`append`/`verify_chain`/`rebuild_projection` 留；`acquire_lease`/`renew_lease`/`force_expire` **退役** | 租约交给 Restate |
| `runtime/engine.py`（281 行） | **退役** | 控制流改由 `runtime/workflows.py` + `runtime/steps.py` 表达 |
| `runtime/tools.py`（117 行） | **改造**为 `tools/gateway.py` | 保留 Schema 校验 + 幂等，加白名单/身份 |
| `runtime/planner.py`（118 行） | **改造** | `ScriptedPlanner` 留作测试替身；补 `LLMPlanner` |
| `store/db.py`（87 行） | **搬**，加 `org_id` 维度 | SQLite 起步，接口按 Postgres 设计 |
| `cli.py`（342 行） | **重写**轻量版 | 命令面收窄 |

预计净搬入约 **600–700 行**，新增 **1200–1600 行**（workflow/steps/gates/mcp/memory/eval）。

## 需要现在就盯住的风险

| 风险 | 影响 | 缓解 |
|---|---|---|
| Restate 服务端无 Windows 包 | 本机只能 WSL/Docker 跑 | 已确认有 WSL2 Ubuntu；`scripts/dev.ps1` 做检测 |
| Python SDK 与 3.14 兼容性未验证 | 可能要降级到 3.12 venv | S1 第一步就验证，失败则用 3.12 |
| durable 回调内的闭包捕获可变状态 | 重放漂移，测试难发现 | code review 清单项；`steps.py` 里统一用快照传参 |
| Restate 语义泄漏到业务层 | 换底座成本高 | `runtime/workflows.py` 是唯一 import restate 的模块（约定，靠 review 保证） |
| 服务端许可 | 商用受限 | 当前仅本地验证与毕设，交付前核对许可文本 |

## 一句话

> Restate 买的是"执行不会丢"，买不到"这一步算不算数"。后者才是这道题的分数所在，
> 也是审计账本必须自己写、且必须与执行日志分开的原因。

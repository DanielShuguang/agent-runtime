# 10 · Restate 适配层（R4）

## 1. 目标与边界

R4 只做**适配**，不复制业务状态机：

- 业务状态机仍然只有 `src/agent_runtime_v2/runtime/workflows.py` 的
  `async run_agent(ctx, req, deps)` 一份实现；
- 本地内核（B 方案）用 SQLite journal + signals 提供 durable 语义；
- Restate 适配层把同一个 `run_agent` 接到 Restate SDK 1.6.0 的 durable
  `Context` 上，由 Restate journal / promise / durable timer 提供 durable 语义；
- 适配层不联网、不依赖 SMTP；`build_deps` 只装配 SQLite ledger、内建工具和
  脚本规划器，真实工具调用是否联网由工具自身决定。

允许改动的文件只有：

| 文件 | 职责 |
| --- | --- |
| `src/agent_runtime_v2/runtime/restate_app.py` | `RestateDurableContext`、`build_deps`、`run_agent_restate`、`AgentRun` Workflow |
| `tests/test_restate_adapter.py` | 离线假 Context 测试（真实 Restate 服务端路径未执行） |
| `docs/10-restate-adapter.md` | 本文档 |

## 2. Restate SDK 1.6.0 关键结论

以下结论来自本仓库 venv 中 `restate-sdk==1.6.0` 的源码与本地探针：

1. `Context.run(name, action, serde=..., max_attempts=..., type_hint=..., args=None)`
   是**同步方法**，返回 `RestateDurableFuture`，必须 `await` 才执行；它**不接受**
   `*args/**kwargs`，只有位置参数元组 `args`。适配层因此把参数收进闭包。
2. SDK 的 `create_run_coroutine` 用 `inspect.iscoroutinefunction(action)` 判断：
   协程函数直接 `await`，同步函数丢进 executor。适配层对协程函数包
   `async def action()`，对同步函数包 `def action()`，保持这一语义。
3. `Context.run` 在没有返回类型提示时使用 `DefaultSerde`，其序列化是裸
   `json.dumps(obj)`。`record_once` 返回 `Event` 数据类，直接返回会触发
   `TypeError: Object of type Event is not JSON serializable`。适配层在 action
   内做与 `LocalDurableContext` journal 相同的归一化：
   `json.loads(json.dumps(value, ensure_ascii=False, sort_keys=True, default=str))`。
   因此 `Event` 会变成字符串、dict/list 保持 JSON 形状；现有调用方都忽略
   `intent/result` 的返回值，`plan` 与工具结果本身是 JSON 兼容 dict。
4. `WorkflowContext.promise(name)` 返回 `DurablePromise`，用
   `await promise.value()` 等待；`WorkflowSharedContext` 也有 `promise`，shared
   handler 可以用 `await ctx.promise(name).resolve(value)` 唤醒工作流。
5. `Context.sleep(delta: timedelta)` 是 durable timer。超时等待必须用
   `restate.select(...)` 同时等 `promise.value()` 与 `sleep(...)`；`select` 只接受
   同一上下文的 `ServerDurableFuture`，所以传 `promise.value()`，不要传 promise
   对象本身。返回 `[key, value]`，`key == "timeout"` 表示超时。
6. `Workflow` 的 1.6.0 绑定方式是**实例上应用装饰器**：
   `self.run = self.main()(self.run)`、`self.approve = self.handler()(self.approve)`；
   `restate.app([instance])` 返回 ASGI app。`main` 是 workflow handler，`handler`
   是 shared handler（用于 `approve` signal）。
7. `restate.create_test_harness` 需要 `hypercorn`、`testcontainers`、`httpx2` 和
   Docker；当前 Windows/Python 3.14 venv 中这些依赖缺失（顶层
   `create_test_harness` 只是抛 `ImportError` 的占位函数），因此**没有运行真实
   Restate harness**。

## 3. 适配映射表

| 能力 | 本地内核（B 方案） | Restate 适配层 | 重放语义 |
| --- | --- | --- | --- |
| durable 步骤 | `LocalDurableContext.run` 读写 `journal` 表 | `RestateDurableContext.run` → `ctx.run(name, action)` | 同名 `run` 命中 journal 时直接返回旧值，不执行 action |
| 参数传递 | `run(name, fn, *args, **kwargs)` | 闭包捕获 `*args/**kwargs`；同步/异步分别包装 | 参数只参与 action 执行，不进 journal |
| 计划 | `await ctx.run("plan", generate)` | 同左，`generate` 是 async action | 恢复时 `plan` 从 journal 取，不重新调 planner |
| 工具调用 | `ctx.run("call:<sid>", gateway.invoke, ...)` | 同左；返回值 JSON 归一化 | 已完成的 call 不再执行；失败调用由上层重试 |
| 审批等待 | `ctx.promise(name, timeout_s)` 查 `signals` 表；无信号抛 `Suspended` | `ctx.promise(name)` + `select(promise.value(), sleep)` | 操作员 signal 唤醒；超时抛 `TimeoutError`，gates 记为拒绝 |
| 审批 signal | `LocalRuntime.approve` 写 `signals` 行 | `AgentRun.approve` shared handler `resolve("approve:<sid>")` | promise 只解析一次；重复 approve 不会改写已决定事件 |
| 超时 | journal 记录 deadline，轮询时抛 `TimeoutError` | durable `sleep` + `select`，不占轮询线程 | 超时结果同样落 ledger（`by="timeout"`） |
| 审计事件 | `record_once` 写 SQLite，幂等 | 同左（`workflows` 不感知 Restate） | ledger 幂等，重放不重复事件 |
| 副作用去重 | `SideEffectStore` + `idempotency_key` | 同左，Restate 重试 `call` 时仍走同一 key | 外部副作用至多一次（窗口风险见 §7） |

超时分支的等价点：

```python
# 本地：promise 无 signal 时，deadline 到期抛 TimeoutError
# Restate：
key, value = await restate.select(
    signal=promise.value(),
    timeout=ctx.sleep(timedelta(seconds=timeout_s)),
)
if key == "timeout":
    raise TimeoutError(...)
```

`gates.await_approval` 捕获 `TimeoutError` 后写入
`APPROVAL_RESOLVED{decision:"rejected", by:"timeout"}`；随后 `run_agent` 写
`RUN_CANCELLED`。两种内核的事件序列一致。

## 4. 与本地内核的差异

1. **挂起形态不同**：本地 `LocalRuntime.execute` 在无 signal 时抛 `Suspended`，
   返回 `waiting_approval` 摘要，进程/调用方可以退出；Restate 的 `run` handler
   会停在 durable promise 上（由 Restate 挂起 invocation），审批后继续同一个
   invocation。对调用方来说，前者是“先返回、以后 resume”，后者是“请求保持
   挂起”。
2. **durable 存储不同**：本地是 SQLite `journal`/`signals` 表；Restate 是服务端
   journal + promise 状态。两者的“至多执行一次”边界都由各自 substrate 保证。
3. **调度不同**：本地由调用方显式 `execute/resume`；Restate 由服务端重试、
   路由和恢复。`run_agent` 仍是“从头跑、靠已完成步骤与 journal 跳过”。
4. **返回值归一化**：两种内核都会把 action 返回值写成 JSON 值；`Event` 数据类
   在本地 journal 里也会被 `default=str` 变成字符串。适配层显式做同样的事，
   避免 Restate `DefaultSerde` 序列化失败。
5. **进程模型**：`AgentRun` 实例在部署进程内是单例，`dependencies()` 惰性建一次
   SQLite 连接与工具表；Restate 可能并发调用 handler，SQLite 连接以
   `check_same_thread=False` + 事务串行化处理。
6. **非 durable 的账本写入**：`run_agent` 的 `RUN_CREATED`/`RUN_CLAIMED` 在
   `ctx.run` 之外直接写 ledger。它们用 `record_once` 的 `match` 做幂等，所以重放
   不会重复；但这意味着 ledger 必须与 invocation 一样持久，不能只放在内存里。
   `BUILTIN_TOOLS` 的注册和 SQLite 路径由 `build_deps` 固定，不随重放变化。
7. **审批前置校验**：本地 `LocalRuntime.approve` 会校验 run 状态、pending step
   和 registry 权限；`AgentRun.approve` 是 Restate shared handler，只校验 payload
   并 resolve promise，不做 ledger 状态校验（部署鉴权交给 Restate/网关）。因此
   提前审批或取消后审批可能被 promise 接受；R4 假设操作员只在收到
   `waiting_approval` 后审批。若要完全对齐，可在 handler 中加 ledger 检查。

## 5. 运行方式

Restate 服务端在 WSL 中启动，命令与健康检查见
[`docs/06-env-windows.md`](06-env-windows.md)：

```powershell
wsl -d Ubuntu -- bash -lc "cd ~/restate && nohup ./restate-server > restate.log 2>&1 &"
curl.exe -s http://localhost:9070/health
```

部署 app（Windows 侧；当前 venv **未安装** uvicorn/hypercorn，需要先
`pip install uvicorn`）：

```powershell
.venv\Scripts\python.exe -m uvicorn agent_runtime_v2.runtime.restate_app:app `
  --host 0.0.0.0 --port 9080
```

在 WSL 中把 deployment 注册到 Restate（`<WINDOWS_HOST_IP>` 用 WSL 访问 Windows
主机的地址）：

```bash
cd ~/restate
./restate deployments register http://<WINDOWS_HOST_IP>:9080
```

调用 workflow（示意；Restate ingress 默认 8080）：

```powershell
curl.exe -X POST "http://localhost:8080/AgentRun/run_demo/run" `
  -H "content-type: application/json" `
  -d '{\"run_id\":\"run_demo\",\"task\":\"调研 Restate\",\"user_id\":\"u1\",\"org_id\":\"default\"}'
```

审批（同一个 workflow key）：

```powershell
curl.exe -X POST "http://localhost:8080/AgentRun/run_demo/approve" `
  -H "content-type: application/json" `
  -d '{\"step_id\":\"s4\",\"decision\":\"approved\",\"by\":\"alice\"}'
```

关键约束：`AgentRun` 的 workflow key 必须与请求里的 `run_id` 一致，否则
`run` 与 `approve` 落在不同实例上，`approve` 解析不到审批 promise。
`AgentRun.run` 在 `ctx.key()` 非空时会强制校验，不一致直接抛 `TerminalError`。

`restate.app` 生成的是 ASGI app，也可以自行用任意 ASGI server 托管；本仓库
只导出 `app`/`endpoint`，不内置服务器。

## 6. 已验证 / 未验证边界

已验证（`tests/test_restate_adapter.py`，假 Context + monkeypatch `select`）：

- `run` 对同步/异步函数、`*args/**kwargs` 的映射，以及同名 journal 命中不重复执行；
- 非 JSON 返回值（`Event` 形状的数据类）归一化后不再触发 Restate 序列化错误；
- `promise` 无超时、signal 先到、超时三分支；超时使用 durable sleep；
- `build_deps` 的 SQLite 路径、内建工具注册、`allowed`、审批超时和脚本规划器；
- 5 步端到端：4 次工具调用、s4 审批通过、`completed`、5 个 `STEP_COMPLETED`；
- 审批拒绝、审批超时：`cancelled`，不执行 `send_email`，事件落 ledger；
- 崩溃重放：第一次 `call:s4` 抛 `WorkerCrash`，第二次只重跑 `call:s4/result:s4`，
  s1–s3 不重复调用，`send_email` 成功副作用仅一次；
- `AgentRun` 的 `run` 为 workflow handler、`approve` 为 shared handler，
  `app`/`endpoint` 可调用，`approve` 正确 resolve promise；
- `AgentRun.run` 校验 workflow key 与 `run_id` 一致，非法请求/不一致 key 抛
  `TerminalError`。

未验证（必须如实说明）：

- **真实 Restate 服务端/harness 未跑**。原因：`restate-sdk[harness]` 需要
  hypercorn、testcontainers、httpx2 和 Docker；当前 Windows/Python 3.14 venv
  未安装这些依赖，且任务禁止联网/Docker/WSL。
- 未验证 Restate 服务端对 `ctx.run` 的实际 journal 写入、HTTP/2 ingress、
  workflow key 路由、shared handler resolve promise 的端到端行为；这些由
  SDK 源码和类型/注册探针推断，未经过真实服务。
- 未验证 uvicorn 托管、deployment 注册、跨进程恢复；命令仅作参考。
- 未验证多 worker 并发、promise 重复 resolve、Restate 重试策略
  （`RetryPolicy`/`InvocationRetryPolicy`）与 `WorkerCrash` 的真实交互。

## 7. 已知限制与 TODO

1. **非 durable 的 ledger I/O**：`RUN_CREATED`/`RUN_CLAIMED` 在 `ctx.run` 外。
   当前依赖 ledger 的持久性与 `record_once` 幂等；如果未来 ledger 变成非持久
   存储，需要把这两步也搬进 `ctx.run`（会改变 `run_agent` 的行为，须同步 B 方案）。
2. **side-effect 窗口**：`Gateway.invoke` 是“先查幂等表、再调用、最后写表”。
   进程在“外部调用成功、写表前”崩溃时，Restate 重试会再次调用工具；邮件用
   确定性 `external_id` 兜底，其他副作用工具需要自己的幂等键。与本地内核
   风险相同，不是适配层引入的。
3. **审批 promise 只解析一次**：重复 `approve` 可能触发 Restate 的重复完成
   错误；调用方应把重复审批视为幂等重试。`gates` 会先读 ledger 已有决定，
   已决定时不再等待 promise。
4. **运行时依赖未安装**：`uvicorn`/`hypercorn` 不在当前 venv；要在本机真实
   跑服务器需额外安装。测试用 `pytest.importorskip("restate")` 保护，未装
   Restate 时不会收集失败。
5. **恢复时的 planner 一致性**：`plan` 已进 journal，恢复不会重新规划；但如果
   ledger 里的 plan 与 journal 中的 plan 不一致，以 ledger 的 `state.plan` 为准。
   这是 `run_agent` 现有的语义，两种内核相同。

## 8. B 方案如何保证同一语义

B 方案（本地内核）与 R4 共用：

- 同一个 `run_agent` 状态机、同一个 `RuntimeDeps`、同一套 `record_once` 事件；
- 同一个 `Ledger` 投影（`state.plan`、`state.steps`、审批决定）；
- 同一个 `gates.await_approval` 与 `steps.execute_step`。

差异只在 durable 上下文实现：

| 语义 | `LocalDurableContext` | `RestateDurableContext` |
| --- | --- | --- |
| journal | SQLite `journal` 表，按 `(run_id, name)` | Restate server journal，按 invocation + name |
| promise | `signals` 表 + deadline 行，无 signal 抛 `Suspended` | `DurablePromise` + `select`/`sleep` |
| 恢复入口 | `LocalRuntime.execute/resume` | Restate 重试 invocation |
| 审批入口 | `LocalRuntime.approve` 写 signal 行 | `AgentRun.approve` shared handler resolve promise |

因此 R4 的测试直接复用 B 方案的状态机断言：5 步摘要、事件类型、审批决定、
崩溃重放后的步骤状态。只要这两个上下文满足同一组 `run/promise` 契约，
上层语义就一致；后续新增业务逻辑只需改 `workflows`，两个适配层同时受益。

## 9. 测试运行

```powershell
.venv\Scripts\python.exe -m pytest tests/test_restate_adapter.py -q -o addopts=""
.venv\Scripts\ruff.exe check src/agent_runtime_v2/runtime/restate_app.py tests/test_restate_adapter.py
.venv\Scripts\python.exe -m pytest -q -o addopts=""
```

本次实测结果见交付报告；真实 Restate 服务端路径未实测，原因见 §6。

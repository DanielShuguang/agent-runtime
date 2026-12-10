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
   路由和恢复。两者都“从头跑、靠 journal 跳过已完成步骤”。
4. **控制流只能来自 journal**：这是真实 Restate 跑通后暴露、并已修复的关键差异。
   Restate 重试会重放固定的 durable 命令序列（`plan`、`intent:s1`、`call:s1`…），
   如果 handler 用审计账本投影决定“下一步做什么”，账本多出一两条事件就会让
   重放走上不同分支，服务端报 `570 Found a mismatch between the code paths`。
   因此 `run_agent_restate` 是独立实现：计划、工具意图、调用、结果全部包在
   `ctx.run` 里，账本只做幂等补记（`record_once`），不参与分支判断。
   本地内核没有这个约束，可以继续用 `state` 做控制流。
5. **返回值归一化**：两种内核都会把 action 返回值写成 JSON 值；`Event` 数据类
   在本地 journal 里也会被 `default=str` 变成字符串。适配层显式做同样的事，
   避免 Restate `DefaultSerde` 序列化失败。
6. **进程模型**：`AgentRun` 实例在部署进程内是单例，`dependencies()` 惰性建一次
   SQLite 连接与工具表；Restate 可能并发调用 handler，SQLite 连接以
   `check_same_thread=False` + 事务串行化处理。
7. **非 durable 的账本写入**：`RUN_CREATED`/`RUN_CLAIMED` 在 `ctx.run` 之外直接写
   ledger。它们用 `record_once` 的 `match` 做幂等，所以重放不会重复；但这意味着
   ledger 必须与 invocation 一样持久，不能只放在内存里。
   `BUILTIN_TOOLS` 的注册和 SQLite 路径由 `build_deps` 固定，不随重放变化。
8. **审批前置校验**：本地 `LocalRuntime.approve` 会校验 run 状态、pending step
   和 registry 权限；`AgentRun.approve` 是 Restate shared handler，只校验 payload
   并 resolve promise，不做 ledger 状态校验（部署鉴权交给 Restate/网关）。因此
   提前审批或取消后审批可能被 promise 接受；R4 假设操作员只在收到
   `waiting_approval` 后审批。若要完全对齐，可在 handler 中加 ledger 检查。

## 5. 运行方式（WSL 实测路径）

> 本机 Windows 与 WSL 之间 **端口互不可达**（Windows 访问不了 WSL 的
> `127.0.0.1:9070`，WSL 也连不上 Windows 的网关地址），所以服务端和 endpoint
> 都跑在 WSL 内；审计库放 Linux 侧 `/root/restate/audit.db`，避开 9p 文件锁。
> 2026-12-10 用 Restate 1.8.1 + restate-sdk 1.6.0 + uvicorn 0.56.0 实测通过。

一次性准备（Ubuntu 22.04，root）：

```bash
apt-get install -y python3 python3-venv python3-pip
python3 -m venv /root/arv2-venv
/root/arv2-venv/bin/pip install "restate-sdk==1.6.0" uvicorn
# Restate 服务端（musl 单文件）
curl -L -o /tmp/restate.tar.xz \
  https://github.com/restatedev/restate/releases/download/v1.8.1/restate-server-x86_64-unknown-linux-musl.tar.xz
tar -xJf /tmp/restate.tar.xz -C /root/restate
```

启动服务端（必须用长驻 job 托住；`nohup &` 在 wsl 命令退出后会被杀）：

```bash
/root/restate/restate-server-x86_64-unknown-linux-musl/restate-server \
  --base-dir /root/restate/data --no-logo
curl -s http://127.0.0.1:9070/health    # 200
```

启动 endpoint（项目根目录，审计库用绝对路径）：

```bash
cd /mnt/e/workspace/full-stack/agent-runtime-v2
ARV2_DATABASE_URL=sqlite:////root/restate/audit.db \
  /root/arv2-venv/bin/python -X utf8 scripts/restate_serve.py \
  --host 127.0.0.1 --port 9080 --db /root/restate/audit.db
```

注册 deployment。**必须带 `use_http_11`**：Restate 1.8 默认用 HTTP/2 发现，
uvicorn 只有 HTTP/1.1，否则报 `META0014 ... server possibly supports only
HTTP1.1`：

```bash
curl -sS -X POST http://127.0.0.1:9070/deployments \
  -H 'content-type: application/json' \
  -d '{"uri":"http://127.0.0.1:9080","use_http_11":true}'
```

成功返回部署 id 与 `AgentRun` 的 `run`(Workflow)/`approve`(Shared) 两个 handler。

调用与检查（`scripts/restate_wsl.sh` 已封装，`--db` 显式传给 CLI）：

```bash
scripts/restate_wsl.sh run   run_demo "调研 Restate"
scripts/restate_wsl.sh inspect run_demo --events
scripts/restate_wsl.sh verify  run_demo
scripts/restate_wsl.sh approve run_demo s4 approved --by alice
```

注意：`restate_serve.py` 默认用 `ScriptedPlanner()`（无审批步骤）。设置
`ARV2_RESTATE_APPROVAL=1` 后改为 `ScriptedPlanner(with_approval=True)`，第 4 步
`s.send_email` 会等待 `approve:s4` promise；审批演练命令：

```bash
ARV2_RESTATE_APPROVAL=1 scripts/restate_serve.py --host 127.0.0.1 --port 9080 \
  --db /root/restate/audit.db
scripts/restate_approval.sh run_approval_2 "Python 官方教程 入门" approved
scripts/restate_approval.sh run_approval_3 "Python 官方教程 入门" rejected
```

30 分钟长任务（慢工具模式，每步 300 秒、共 6 步）：

```bash
ARV2_RESTATE_SLOW_SECONDS=300 ARV2_RESTATE_SLOW_STEPS=6 scripts/restate_serve.py \
  --host 127.0.0.1 --port 9080 --db /root/restate/audit.db
scripts/restate_long.sh run_long_30min2 30 6
# 中途崩溃演练：发车 720 秒后 kill -9，再重启 endpoint
scripts/restate_long_crash.sh run_long_crash 30 6 720
```

崩溃恢复演练（`scripts/restate_crash.sh`）：后台发起调用 → `kill -9` endpoint →
`setsid nohup` 拉起 endpoint → 等 Restate 重放 → CLI 校验。实测
`run_crash_1796918788` 在 kill 后恢复为 `completed`，17 条事件、链完整，无
`step.failed`/`run.failed`。

关键约束：`AgentRun` 的 workflow key 必须与请求里的 `run_id` 一致，否则
`run` 与 `approve` 落在不同实例上，`approve` 解析不到审批 promise。
`AgentRun.run` 在 `ctx.key()` 非空时会强制校验，不一致直接抛 `TerminalError`。

`restate.app` 生成的是 ASGI app，也可以自行用任意 ASGI server 托管；本仓库
导出 `app`/`endpoint`，并提供 `scripts/restate_serve.py` 作为 WSL 下的最小宿主。

## 6. 已验证 / 未验证边界

### 6.1 假 Context 单元测试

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

### 6.2 真实 Restate 1.8.1 + uvicorn 实测（2026-12-10）

已验证：

- deployment 注册（`use_http_11`）、`AgentRun` 的 workflow/shared handler 发现；
- 真实 5 步运行：`run_restate_5` → `completed`、s1–s5 全 done、4 次工具调用、
  17 条审计事件，`verify` 链完整；
- `kill -9` endpoint 后由 Restate 重放恢复：`run_crash_1796918788` →
  `completed`、17 条事件、无失败事件、链完整；工具返回的
  `deduped` 与 outbox 文件也一致（同为 `mail_0451…`）；
- **审批通过**：`run_approval_2` 先停在 `waiting_approval`（14 条事件，pending
  s4），调 `/AgentRun/<id>/approve` 后 run handler 被 promise 唤醒，最终
  `completed`、19 条事件、链完整，`approvals.s4.decision=approved、resolved_by=alice`；
- **审批拒绝**：`run_approval_3` 拒绝后 `status=cancelled`、16 条事件、s4 未执行
  `send_email`，审批记录为 `rejected`；
- **30 分钟长任务**：`run_long_30min2`（6 段 300 秒慢工具）→ `completed`、
  6/6 步、`tool_calls=6`、22 条事件、链完整，墙钟 **1815 秒**（30.25 分钟）；
  每分钟进度见 [reports/restate-long-30min.log](reports/restate-long-30min.log)；
- **长任务中途崩溃**：`run_long_crash` 在第 720 秒（s3 的 300 秒 sleep 中）
  `kill -9` endpoint 并重启，Restate 从 journal 重放，最终 `completed`、
  6/6 步、22 条事件、链完整，墙钟 1934 秒；见
  [reports/restate-long-crash.log](reports/restate-long-crash.log)；
- 审计账本与 Restate journal 并行写入后的事件序列与本地内核相同。

仍未验证 / 已知偏差：

- **kill 时机的精确性**：短任务演练在调用开始约 3 秒后杀进程，长任务演练固定
  在 720 秒（s3 sleep 中）杀进程；命中的都是“工具执行中”。“外部副作用已发生、
  但 journal 尚未记录”的窄窗口仍由本地子进程测试
  （`test_real_process_crash_does_not_duplicate_email`）覆盖，Restate 侧未做逐点注入。
- 多 worker/多副本、promise 重复 resolve、Restate `RetryPolicy` 与
  `WorkerCrash` 的真实交互未验证。
- outbox 用“内容哈希”命名：两次运行若抓到同一页面、摘要相同，会写同一个文件。
  这是工具实现（确定性 external_id）的行为，不是重复发送；但**不能**用
  “outbox 文件数不变”作为“没有重复副作用”的证据，要结合事件里的
  `deduped` 与 `tool.result` 条数判断。

## 7. 已知限制与 TODO

1. **非 durable 的 ledger I/O**：`RUN_CREATED`/`RUN_CLAIMED` 在 `ctx.run` 外。
   当前依赖 ledger 的持久性与 `record_once` 幂等；如果未来 ledger 变成非持久
   存储，需要把这两步也搬进 `ctx.run`（会改变 `run_agent` 的行为，须同步 B 方案）。
   真实 Restate 演练证明：进程在两者写完后被杀，重放不会重复（`match` 命中）。
2. **side-effect 窗口**：`Gateway.invoke` 是“先查幂等表、再调用、最后写表”。
   进程在“外部调用成功、写表前”崩溃时，Restate 重试会再次调用工具；邮件用
   确定性 `external_id` 兜底，其他副作用工具需要自己的幂等键。与本地内核
   风险相同，不是适配层引入的。
3. **审批 promise 只解析一次**：重复 `approve` 可能触发 Restate 的重复完成
   错误；调用方应把重复审批视为幂等重试。`gates` 会先读 ledger 已有决定，
   已决定时不再等待 promise。
4. **运行时依赖**：真实宿主需要 WSL 里装 `restate-sdk==1.6.0` 与 `uvicorn`；
   Windows venv 未装（测试用 `pytest.importorskip` 保护）。注册时必须
   `use_http_11: true`，否则 META0014。
5. **控制流与账本解耦**：`run_agent_restate` 不再读 `state.plan` 决定分支
   （见 §4 第 4 条）；本地 `run_agent` 仍用账本投影。两者共享事件与步骤语义，
   但**不是同一个函数**，修改其中一个时要同步检查另一个的事件断言。

## 8. B 方案如何保证同一语义

B 方案（本地内核）与 R4 共用：

- 同一套 `RuntimeDeps` 与 `record_once` 事件；
- 同一套步骤执行语义（`resolve_args`、`call_key`、`tool.intent/tool.result`）；
- 同一个 `Ledger` 投影（`state.plan`、`state.steps`、审批决定）供查询与校验；
- 同一套审批信号（本地 `signals` 表 / Restate `DurablePromise`，事件形状一致）。

差异在编排入口与 durable 上下文实现：Restate 用 `run_agent_restate`，控制流
只来自 journal；本地用 `run_agent`，控制流来自账本投影（见 §4 第 4 条）。

| 语义 | `LocalDurableContext` | `RestateDurableContext` |
| --- | --- | --- |
| journal | SQLite `journal` 表，按 `(run_id, name)` | Restate server journal，按 invocation + name |
| promise | `signals` 表 + deadline 行，无 signal 抛 `Suspended` | `DurablePromise` + `select`/`sleep` |
| 恢复入口 | `LocalRuntime.execute/resume` | Restate 重试 invocation |
| 审批入口 | `LocalRuntime.approve` 写 signal 行 | `AgentRun.approve` shared handler resolve promise |

因此 R4 的测试直接复用 B 方案的状态机断言：5 步摘要、事件类型、审批决定、
崩溃重放后的步骤状态。只要这两个内核写出同一套事件，审计与评测就无需区分
是本地还是 Restate 跑出来的。

## 9. 测试运行

```powershell
.venv\Scripts\python.exe -m pytest tests/test_restate_adapter.py -q -o addopts=""
.venv\Scripts\ruff.exe check src/agent_runtime_v2/runtime/restate_app.py tests/test_restate_adapter.py
.venv\Scripts\python.exe -m pytest -q -o addopts=""
```

真实服务的运行与演练命令见 §5；实测记录见 §6.2，原始日志在
`docs/reports/restate-e2e.log.md`。

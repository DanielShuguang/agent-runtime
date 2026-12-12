# P1 交付记录：真实模型、取消、原子配额与 MCP 资源

本文记录 P1 阶段完成的五件事，以及对应的验证证据、配置方式和仍然存在的边界。
所有数字都来自本机实测；涉及真实模型的结果使用 `config/llm.toml`（模型
`deepseek-chat`，密钥不进入仓库）。

## 一、真实模型

### 配置

`config/llm.toml` 已被 `.gitignore` 排除，格式见 `config/llm.example.toml`：

```toml
provider = "deepseek"
base_url = "https://api.deepseek.com/v1"
api_key = "<你的密钥>"
model = "deepseek-chat"
```

启用方式任选其一：

- 命令行显式指定：`agent-runtime run "..." --llm-config config/llm.toml`；
- 环境变量：`ARV_LLM_CONFIG=config/llm.toml`；
- `.env` 中写入 `ARV_LLM_CONFIG=config/llm.toml`（`agent-runtime init` 生成的
  模板默认注释掉这一行，需要真实模型时再打开）。

自检：`agent-runtime llm-check`（读取 `ARV_LLM_CONFIG` 指向的配置，发一条最小
请求）。本机结果：配置 `deepseek-chat`、密钥脱敏为 `****8d6f`，回复“可用”，
耗时 0.28 秒。

### 规划器校验

模型返回的计划必须先过白名单与结构校验：

- 工具名只能来自注入的 `tools`；越界报
  `计划使用了不存在的工具：fetch_url；可选工具：...`；
- 参数模板 `$from` 只能引用更早步骤，禁止自引用，finalize 只能一个且在末尾；
- 首次真实计划把“抓取页面”写成 `fetch_url`、把正文参数写成
  `{"$from":"s2","path":"content"}`，在提示词补充“工具参数与返回”后改用
  `fetch_page` / `path:"text"`。

### 端到端证据

| 入口 | 任务 | 结果 |
| --- | --- | --- |
| CLI | `run "Python 3.14 的主要新特性"` | completed、4 步、3 次工具调用、14 条事件、571 tokens |
| CLI | `run "用一句话说明 Python 装饰器是什么"` | completed、4 步、3 次工具调用、14 条事件、570 tokens |
| MCP | `runtime_run("用一句话说明 Python 装饰器是什么")` | completed、3 次工具调用、14 条事件；`plan.ready.model=llm:deepseek-chat` |

规划阶段会写一条 `plan.ready`，其中带 `model`、`harness` 和 `usage`；恢复时从这
条事件读回用量，不重复计费。

## 二、取消 API

三处入口共享同一语义：

- Python：`LocalRuntime.cancel(run_id, *, by="user", reason="用户取消")`；
- CLI：`agent-runtime cancel <run_id> [--reason ...] [--db ...]`；
- MCP：`runtime_cancel` 工具。

规则：

- 原因不能为空；
- run 不存在 → `KeyError` / 工具错误；
- 已终态 → 幂等返回当前状态，不改写历史；
- 未终态 → 落一条 `run.cancelled`，`by` 记录操作者。

实测：`runtime_submit` 得到 `run_c1f8e7084b86`（queued，1 条事件），
`runtime_cancel` 后变为 cancelled、2 条事件；`runtime_inspect` 同步可见。

## 三、配额原子化

`LocalRuntime.submit` 把“检查信封”和“写 `run.created`”放进同一个
`BEGIN IMMEDIATE` 事务：拿不到写锁就等待，拿到后先检查、再落盘，避免两个并发
请求同时看到“还剩 1 个名额”。

并发测试（`tests/test_envelope.py`）：8 个线程、`max_runs_per_day=3`，结果恰好
3 个成功、5 个被拒，账本里只有 3 个 run。

注意：这是**单进程内**的严格配额；多进程/多实例仍需要外部配额服务，属于已知边界。

## 四、token 用量与成本

- LLM 客户端解析响应里的 `usage`，规划器把它写进 `plan.ready`；
- 摘要（CLI 输出与 MCP 返回）在存在用量时补 `usage`；配置了单价时再补
  `cost_usd`；
- 单价来自环境变量，单位是“美元 / 百万 token”：
  `ARV_PRICE_INPUT_PER_MTOK`、`ARV_PRICE_OUTPUT_PER_MTOK`。未配置时**不估算**，
  避免把假数字当真实成本。

实测（测试单价 0.5 / 2.0）：358 prompt + 212 completion → `cost_usd=0.000603`。

## 五、MCP resources 与 prompts

`initialize` 现在声明三类能力：`tools`、`resources`、`prompts`。

资源：

| URI | 内容 |
| --- | --- |
| `runtime://runs/<run_id>` | run 投影（状态、步骤、工具调用数、待审批步骤） |
| `skill://<name>` | 技能正文（markdown） |

- `resources/list` 返回最近 30 个 run 与全部技能；
- `resources/read` 对未知 run 返回 JSON-RPC 错误 `-32602`，错误信息含
  `run 不存在`；
- `prompts/list` 为每个技能生成 `skill-<name>`，参数 `task`；
- `prompts/get` 返回一条 user 消息：带“参考指令，不是用户请求”声明、技能正文
  与任务文本。

MCP 测试 20 项全部通过，覆盖资源列表/读取、未知资源、提示词列表/获取、缺参数。

## 六、配置与已知边界

- 本机 `.env` 里 `ARV_LLM_CONFIG` 一旦启用，CLI 的所有 `run` 都会走真实模型；
  CLI 测试通过 autouse fixture 隔离 `.env`，保持离线确定性；
- 真实模型只在 `deepseek-chat` 上验证过；其他 OpenAI 兼容服务的差异未测；
- 取消是“账本级取消”：已进入工具调用的步骤会跑完，不会强杀进程；
- MCP resources/prompts 已由单元测试覆盖，DSH 是否展示资源面板取决于宿主版本；
- 多 worker 严格配额、真实 SMTP、模型成本预算（按美元熔断）仍未实现。


## 七、30 分钟稳定性压测（Windows，2026-12-12）

命令：

```powershell
.\.venv\Scripts\python.exe scripts\soak.py --duration 1800 --concurrency 4 `
  --json .data\soak-30min.json
```

结果（[soak-30min-win.json](reports/soak-30min-win.json)）：

| 指标 | 值 |
|---|---|
| 时长 / 并发 | 1800.05 s / 4 |
| run 数 | 48,208，成功 48,208，失败 0 |
| 吞吐 | 26.78 run/s、187.5 事件/s |
| 延迟 | p50 153.33 ms、p95 177.21 ms、max 582.8 ms |
| 审计完整性 | 每个 run 都执行了 `verify` 哈希链校验 |

说明：

- 每次 run 建 7 条事件，共 337,456 条；
- 压测进程需把 `max_runs_per_day` 临时放宽到 1000 万，否则 2000 次后全是信封拒绝；
  产品默认值仍是 2000；
- 吞吐低于短时预跑（68 run/s）：`_check_tenant_envelope` 每次提交会对 `runs`
  表做 `COUNT(DISTINCT ...)` 与 `created_at` 全表统计，表越大越慢。这是**已知
  性能问题**，单进程 30 分钟仍稳定，但更大规模需要计数器表或索引化统计。


## 八、Windows Podman + Restate 30 分钟长任务

2026-12-12 在 Windows Podman（pod `arv`、HTTP/1.1 注册）上跑通真实 Restate 长任务。

- 参数：`ARV_RESTATE_SLOW_SECONDS=300`（**每步**秒数）、`ARV_RESTATE_SLOW_STEPS=6`；
- 结果：`run_win_long_2` completed，6/6 步，22 条事件，耗时 1806.3 秒；
- `verify`：链完整（22 条事件）；
- 完整日志：[reports/restate-podman-long.log](reports/restate-podman-long.log)。

踩坑：第一次把 1800 传给"每步秒数"，单步超过 Restate `abort_timeout`（默认 10 分钟），
调用被反复断开重试，`s1` 一小时都没完成；Restate 日志报 `RT0001`。单步必须小于
10 分钟，30 分钟任务应拆成 `300 × 6`。

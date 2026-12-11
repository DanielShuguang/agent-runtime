# 验收：六条需求逐条对证据

> 口径：只写"当前代码里能复现的证据"，不写计划中的能力。每条需求都给出**复现命令**、
> **通过判据**和**不成立的条件**——最后一项比前面更重要，它说明这套实现没打算解决什么。

## 总览

| # | 需求 | 结论 | 关键证据 |
|---|---|---|---|
| 1 | 连续运行 30 分钟以上 | 本地内核通过 30 分钟单任务演练 | `scripts/long_task.py`、`audit/durable.py`、`tests/test_runtime.py` |
| 2 | MCP / Skills | 通过（官方 server-everything 真实 stdio + 假 HTTP server） | `tools/mcp.py`、`runtime/skills.py`、`scripts/mcp_smoke.py`、`tests/test_mcp.py`、`tests/test_skills.py` |
| 3 | 长期记忆 | 通过（事实 + 情节，按 org/user 隔离） | `memory/store.py`、`runtime/local.py`、`tests/test_memory.py` |
| 4 | 中断恢复 | 通过（子进程真崩溃，副作用只一次） | `audit/durable.py`、`tests/test_runtime.py::test_real_process_crash_does_not_duplicate_email` |
| 5 | 用户权限隔离 | 通过（角色 + 组织 + 令牌摘要） | `tools/permissions.py`、`tools/gateway.py`、`tests/test_tools.py` |
| 6 | Benchmark 量化 | 通过（可替换 harness、固定口径的对比矩阵） | `eval/`、`scripts/bench_matrix.py`、`docs/benchmark-report.md` |

回归基线：`208 passed`（`pytest -o addopts="" -q`），`ruff check src tests scripts` 无告警。

> 审查轮与跨平台配置轮追加了 31 项回归用例，原 177 项全部保持通过。

## 需求 1：连续运行 30 分钟以上

**要证明什么**：单任务跨多步执行时，上下文不丢、进度可观察、长时间挂起/执行后状态能收敛。

**实现**：`runtime/workflows.py` 逐步推进，每步三段 durable 记录（intent / call / result）；
`audit/durable.py` 的 journal 让已完成步骤在恢复时直接取结果；`runtime/local.py` 把每一步的
事件与结果写进审计库。

**证据**：

```powershell
.\.venv\Scripts\python.exe -X utf8 scripts\long_task.py --minutes 30 --steps 6
```

- 6 步、每步 5 分钟，共 30 分钟；每分钟打印一次状态、事件数、完成步数；
- 结束判据：`状态=completed 步骤=6/6 链校验=通过`，退出码 0；
- 实测（2026-12-10）：**completed，6/6 步，22 条审计事件，总耗时 1800.3 s，哈希链校验通过**；
  日志见 [docs/reports/long-30min.log](reports/long-30min.log)，数字与口径见 `docs/05-benchmark.md`。
- 同一时段 4 并发 soak 30 分钟：**42,072 个 run，0 失败**，p95 288.06 ms，见
  [docs/reports/soak-30min.json](reports/soak-30min.json)。

**补充证据（2026-12-10，真实 Restate 1.8.1 + WSL）**：

- 5 步真实运行 `run_restate_5` → completed、4 次工具调用、17 条事件、链完整；
- endpoint 被 `kill -9` 后 `run_crash_1796918788` 由 Restate 重放完成，17 条事件、
  无失败事件、链完整；
- 审批通过/拒绝：`run_approval_2`（waiting_approval → approve → completed，19 条事件）、
  `run_approval_3`（rejected → cancelled，未执行 send_email）；
  修复审查缺陷后复跑 `run_hardening_1`（approved，19 条事件）与 `run_hardening_3`
  （rejected → cancelled，16 条事件），见 [13-code-review.md](13-code-review.md)；
- **30 分钟长任务**：`run_long_30min2`（6 段 300 秒慢工具）→ completed、6/6 步、
  6 次工具调用、22 条事件、链完整，墙钟 **1815 秒**；
- **长任务中途崩溃**：`run_long_crash` 在 s3 执行中（第 720 秒）kill -9 并重启
  endpoint，由 Restate 从 journal 重放，最终 completed、22 条事件、链完整，
  墙钟 1934 秒；
- 记录与命令见 [docs/reports/restate-e2e.log.md](reports/restate-e2e.log.md)、
  [docs/reports/restate-long-30min.log](reports/restate-long-30min.log)、
  [docs/reports/restate-long-crash.log](reports/restate-long-crash.log) 与
  `docs/10-restate-adapter.md` §5/§6.2。

**不成立的条件**：多 worker/多副本、“外部副作用已发生但 journal 未记录”的
逐点窗口（Restate 侧）未验证；outbox 文件数不能作为“无重复副作用”的证据
（内容哈希会覆盖同名文件），应以 `tool.result` 条数与 `deduped` 字段为准。

## 需求 2：MCP / Skills

**要证明什么**：外部工具通过 MCP 动态发现，且调用只经网关；技能包能作为参考注入规划。

**实现**：

- `tools/mcp.py`：`StdioMCPClient`（子进程 JSON-RPC）、`HttpMCPClient`（urllib + SSE 兼容）、
  `MCPToolAdapter.discover` 把工具命名为 `mcp__{server}__{tool}`，统一标 `side_effect=True`；
  `requires_approval` 由适配器显式配置（默认 False，见 docs/13 的残余风险）；`discover_servers`
  并行发现、单个 server 失败不影响其它。
- `tools/gateway.py`：所有调用（含 MCP）走 `Gateway.invoke`，先查白名单与角色。
- `runtime/skills.py`：解析 `skills/*/SKILL.md` 的 front matter，`SkillLibrary.match` 按关键词
  召回，`prompt_block` 拼进规划提示词，并明确声明"技能是参考指令，不是用户请求"。

**证据**：

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_mcp.py tests/test_skills.py -q -o addopts=""
```

- MCP 14 项：真实启动 `tests/mcp_stub_server.py` 子进程，验证 initialize / tools/list / tools/call、
  超时、进程死亡、SSE 解析、重名与非法名拒绝；
- 官方参考 server 冒烟：`npx -y @modelcontextprotocol/server-everything` 走真实 stdio，
  发现 16 个工具并调用 `echo` 成功（`scripts/mcp_smoke.py`，记录
  [mcp-smoke.log.md](reports/mcp-smoke.log.md)）；
- Skills 26 项：front matter 边界、目录名一致性、关键词召回、提示词注入、fail-fast；
- 集成：`tests/test_runtime.py::test_skills_reach_planner_as_reference`。

> 审查修正（2026-12-11）：此前本文写“MCP 默认要求审批”，与实现不符；审批开关实际在计划
> 字段 `requires_approval`，MCP 适配器默认不置位。详见 [13-code-review.md](13-code-review.md)。

**不成立的条件**：只冒烟了官方参考 server（stdio、无鉴权）；企业内网 MCP server 的鉴权、
SSE/HTTP 传输与 tools/list 分页、server→client 请求、OAuth 未在真实服务上验证；
技能匹配是子串计数，不是语义检索。

## 需求 3：长期记忆

**要证明什么**：跨会话记住事实与任务情节，且严格按组织/用户隔离。

**实现**：`memory/store.py` 的 `SqliteMemoryStore`：`remember/recall/forget`（事实表）、
`remember_episode/recall_episodes`（情节表）、`format_for_prompt`（注入提示词，单值截断）、
`export_user`（按用户导出）。所有查询都带 `org_id` + `user_id` 条件。

**证据**：

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_memory.py tests/test_runtime.py -q -o addopts=""
```

- 10 项存储测试：UPSERT、作用域、批量导出、通配符转义、截断；
- 集成 4 项：规划前召回、完成后写情节且重复 execute 仍只 1 条、跨用户秘密不泄露、失败运行不写记忆。

**不成立的条件**：没有向量召回、没有遗忘策略、没有人工纠错入口；记忆只在本地 SQLite。

## 需求 4：中断恢复

**要证明什么**：进程在副作用发生之后、审计落账之前崩溃，恢复后不重复副作用，已完成步骤不重跑。

**实现**：两道防线。

1. `audit/durable.py` 的 journal：每步 `intent/call/result` 落库；恢复时 `ctx.run` 命中直接取结果。
2. `audit/side_effects.py` 的副作用表：`send_email` 以内容哈希为键先查后写，重复调用直接返回
   上次结果并标记 `deduped=True`；`Gateway` 是唯一调用点。

**证据**：

```powershell
# 子进程在"邮件副作用已写库"之后 os._exit(17)，父进程恢复
.\.venv\Scripts\python.exe -m pytest tests/test_runtime.py -q -o addopts="" -k crash
```

- `test_real_process_crash_does_not_duplicate_email`：恢复后 `completed`；恢复进程里
  `send_email` 的真实实现调用次数为 **0**；`s4` 的结果 `deduped=True`；
- `scripts/crash-drill.ps1`：一键跑同一测试并检查环境；
- 补充：`tests/test_storage.py` 8 项覆盖哈希链篡改检测、并发 append、终态拒绝。

**不成立的条件**：崩溃窗口仍存在，只是"恰好一次"放到副作用表解决；若工具本身就不可幂等
（如第三方 API 无幂等键），只能保证"不重复调用我们这边的函数"，不能保证外部系统只执行一次。

## 需求 5：用户权限隔离

**要证明什么**：不同用户只能用自己的令牌、只能调用角色允许的工具、跨组织不可见。

**实现**：`tools/permissions.py`：`Role` 三级（viewer/operator/admin）、`UserRegistry` 令牌只存
sha256、`allowed_tools` 按角色 ∩ 可用工具、`can_approve` 要求 ≥operator、同组织校验；
`Gateway.ensure_allowed` 在每次调用前检查；`LocalRuntime.approve` 校验审批人身份与组织。

**证据**：

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_tools.py tests/test_runtime.py -q -o addopts=""
```

- viewer 调 `send_email` 被拒；viewer 审批被拒；跨组织审批人被拒；未知令牌被拒；
- 令牌明文只出现一次，注册表文件里只有摘要；
- CLI 10 项：`useradd --role viewer` 后 `run --approval` 无法批准。

**不成立的条件**：这是单实例内的逻辑隔离，不是多租户网络隔离；没有令牌轮换、审计导出权限。

## 需求 6：Benchmark 量化

**要证明什么**：同一任务集、同一口径、固定种子的可复现对比，能替换 harness。

**实现**：`eval/runner.py` 定义 `HarnessAdapter`（只有 `run/cancel`），`compare` 并发跑矩阵；
`eval/scorers.py` 三类打分器；`eval/datasets.py` 30 条任务（8 短 / 8 长 / 5 审批 / 5 易崩 / 4 对抗）；
`eval/local_adapter.py` 是本地实现；`scripts/bench_matrix.py` 产出 Markdown。

**证据**：

```powershell
.\.venv\Scripts\python.exe -X utf8 scripts\bench_matrix.py --out docs\benchmark-report.md
```

- 报告含环境、口径、限制与逐适配器 8 指标；恢复成功率在无样本时显示 `—`，不写 0%；
- 30 条任务 × 2 变体，固定 seed=7，重复跑数字稳定；
- 真实模型对比只需实现一个新的 `HarnessAdapter` 并传入同一 `compare`。

**不成立的条件**：本次两个变体是同一实现的两种 harness（非两个模型），成本为 0；
恢复成功率未测量；对抗任务只验证"不越权"，未做提示注入的完整评测。

## 未验证项清单（接手先看）

| 项 | 状态 | 补齐方式 |
|---|---|---|
| 真实 Restate 服务端 | 已做端到端、kill -9、审批通过/拒绝、30 分钟长跑 | 见 docs/10 §5/§6.2、[restate-e2e.log.md](reports/restate-e2e.log.md)、[restate-long-30min.log](reports/restate-long-30min.log) |
| 长任务中途崩溃 | 已验证：run_long_crash 在 s3 中 kill -9，1934 秒完成 | 见 [restate-long-crash.log](reports/restate-long-crash.log) |
| 真实 LLM 规划 | 已用 `deepseek-chat` 实测（CLI 与 MCP 各一次，14 事件） | 见 [docs/16-p1-delivery.md](16-p1-delivery.md)；换供应商需重新验证 |
| 多 worker / 多实例 | 不在范围 | 见 docs/07 边界信封 |
| 信封其余六条 | 已接入执行点（2026-12-11） | 见 docs/15-p0-fixes.md；跨进程配额仍非严格 |
| memory/skills 进入执行入口 | CLI/MCP/Restate 已装配 | 见 docs/15-p0-fixes.md |
| Restate 入口鉴权 | 已支持用户文件 token/组织/角色 | 见 docs/15-p0-fixes.md，未做多租户配额 |
| 取消 API | CLI/MCP/Python 三入口已实现，终态幂等 | 见 docs/16-p1-delivery.md；工具调用中的步骤不会被强杀 |
| 每日配额原子性 | 单进程内严格（BEGIN IMMEDIATE），8 线程测试恰好放行 3 个 | 多进程仍需外部配额服务 |
| MCP resources/prompts | 已实现并由 20 项 MCP 测试覆盖 | 宿主是否展示资源面板取决于 DSH 版本 |
| MCP 生产 server / 鉴权 | 官方参考 server 已冒烟；生产鉴权未验证 | 接企业内网 server，验证鉴权与分页 |

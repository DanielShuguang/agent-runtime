# agent-runtime-v2

企业级 Agent Runtime —— 基于 Restate 持久化执行底座重建。

**状态：MVP 已实现（本地 durable 内核）。** 六条需求各有代码、测试与可复核的演练脚本；
Restate 1.8.1 服务端已在 WSL 完成**真实 5 步运行、kill -9 恢复、审批通过/拒绝、
30 分钟长任务、长任务中途崩溃恢复**验证（真实 LLM 未接）。全量 `pytest` 与 `ruff` 均通过。
决策与边界：见 [docs/07-decisions.md](docs/07-decisions.md)；逐条验收证据：见 [docs/11-acceptance.md](docs/11-acceptance.md)。

> 目标：让 Agent 跑 30 分钟以上不丢上下文、不重复副作用、不越权，
> 并且能横向对比不同模型与 Harness 的效果。

## 为什么有 v2

v1（`E:\workspace\full-stack\agent-runtime`，1672 行 Python，纯标准库）已经把最难的三件事验证过了：

| 不变量 | v1 的落点 |
|---|---|
| 事件溯源：append-only 账本 + 哈希链 | `store/event_store.py`（208 行） |
| 租约 + fence：防脑裂，接管必须升 fence | `acquire_lease` / `_assert_lease`（engine） |
| intent/result 两阶段 + 幂等键：副作用恰好一次 | `runtime/engine.py` + `side_effects` 表 |

v2 换的是**执行底座**：持久化、重放、挂起恢复交给 Restate，自己只保留「语义层 + 审计层」。
换来的收益不大（净省 7–10 人日），但换来三样东西：崩溃恢复不用自己调、挂起不烧算力、
以及"审计账本"与"执行日志"彻底分开——后者正是 Benchmark 需要的那个切口。

## 六条需求 → 落点 → 验收

| # | 需求 | v2 实现位置 | 验收方式 |
|---|---|---|---|
| 1 | 运行 30 分钟以上 | `runtime/workflows.py` + `runtime/steps.py` + `audit/durable.py` | `scripts/long_task.py --minutes 30`：单任务分步执行、心跳可见、结束校验哈希链 |
| 2 | MCP / Skills | `tools/mcp.py` + `tools/gateway.py` + `runtime/skills.py` | 官方 `server-everything` 走真实 stdio（16 工具，`scripts/mcp_smoke.py`）；技能包按关键词召回并注入规划提示词 |
| 3 | 长期记忆 | `memory/store.py` + `runtime/local.py` | 事实与会话摘要按 org/user 隔离；完成后把情节写回，规划前召回 |
| 4 | 中断恢复 | `audit/durable.py` + `audit/ledger.py` + 子进程崩溃测试 | 崩溃后重放不重跑已完成步骤；副作用表保证邮件只发一次 |
| 5 | 用户权限隔离 | `tools/permissions.py` + `tools/gateway.py` | 令牌只存摘要；viewer 审批/发信被拒；跨组织不可见 |
| 6 | Benchmark 量化 | `eval/runner.py` + `eval/scorers.py` + `scripts/bench_matrix.py` | 同一任务集、同一口径、固定 seed，输出可复现对比表 |

## 目录

```
agent-runtime-v2/
├── docs/                     决策与设计（先读 00 → 01 → 03）
│   └── adr/                  架构决策记录
├── src/agent_runtime_v2/
│   ├── config.py             信封参数（用户数/工具数/任务上限）
│   ├── domain/               事件模型与状态投影（纯函数，无 IO）
│   ├── audit/                审计账本：write-through，哈希链，可重建
│   ├── runtime/              本地 durable 内核、Restate 适配、审批、规划器、技能包
│   ├── tools/                统一 invoke 网关、内置工具、MCP 适配、角色与令牌
│   ├── memory/               长期记忆（事实表 + 摘要，按用户分区）
│   └── eval/                 评测 runner、打分器、任务集、本地适配器
├── scripts/                  开发、崩溃演练、长跑、并发 soak、评测矩阵
└── tests/                    契约、集成、崩溃、并发与 CLI 测试
```

## 快速开始

```powershell
cd E:\workspace\full-stack\agent-runtime-v2
pwsh scripts/dev.ps1                      # 建 venv + 装 dev 依赖 + 跑全量测试
# 或手动
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\python.exe -m pytest -q -o addopts=""
```

不依赖 Restate / 模型 / 网络的核心命令：

```powershell
# 环境、信封、工具清单
.\.venv\Scripts\python.exe -X utf8 -m agent_runtime_v2.cli doctor
# 用户（令牌只显示一次，文件里只有 sha256）
.\.venv\Scripts\python.exe -X utf8 -m agent_runtime_v2.cli useradd --name 张三 --role operator
# 跑一个五步任务（脚本规划器；send_email 写本地 outbox，不联网）
.\.venv\Scripts\python.exe -X utf8 -m agent_runtime_v2.cli run "查资料并总结" --token <token>
# 需要审批的版本：run --approval，再 approve
.\.venv\Scripts\python.exe -X utf8 -m agent_runtime_v2.cli approve <run_id> s4 --approve --token <token>
# 看事件与校验哈希链
.\.venv\Scripts\python.exe -X utf8 -m agent_runtime_v2.cli inspect <run_id> --events
.\.venv\Scripts\python.exe -X utf8 -m agent_runtime_v2.cli verify <run_id>
# 离线评测（30 条任务，输出 Markdown）
.\.venv\Scripts\python.exe -X utf8 -m agent_runtime_v2.cli bench --out .data\bench.md
```

稳定性与对比演练：

```powershell
# 30 分钟单任务：6 步，每步 5 分钟，每分钟打印事件数
.\.venv\Scripts\python.exe -X utf8 scripts\long_task.py --minutes 30 --steps 6
# 30 分钟并发 soak（4 并发，报告写 JSON）
.\.venv\Scripts\python.exe -X utf8 scripts\soak.py --duration 1800 --concurrency 4
# 两个 harness 变体的对比矩阵
.\.venv\Scripts\python.exe -X utf8 scripts\bench_matrix.py --out docs\benchmark-report.md
```

`Windows` 下注意 `-X utf8`，否则控制台按 GBK 解码中文会花屏。装好后也可直接用入口 `arv2 doctor`。

### 接真实模型（可选）

仓库只提交配置模板，真实密钥写进本地文件，不会进 git：

```powershell
# 1. 生成配置（已存在则跳过；config/llm.toml 已被 .gitignore 忽略）
Copy-Item config\llm.example.toml config\llm.toml
# 2. 编辑 config/llm.toml：base_url、api_key、model
#    模板里已列好 DeepSeek / OpenAI / 通义千问 / Ollama 的地址示例
# 3. 自检（发一次最小请求，打印脱敏配置与模型回复）
.\.venv\Scripts\python.exe -X utf8 -m agent_runtime_v2.cli llm-check
# 4. 用真模型规划 / 运行
.\.venv\Scripts\python.exe -X utf8 -m agent_runtime_v2.cli plan --llm-config config\llm.toml --task "调研 MCP 协议现状"
.\.venv\Scripts\python.exe -X utf8 -m agent_runtime_v2.cli run "调研 MCP 协议现状" --token <token> --llm-config config\llm.toml
```

实现是标准库的 OpenAI 兼容 `/chat/completions` 客户端（`src/agent_runtime_v2/llm.py`），
不装 SDK；换供应商只改 `base_url` 与 `model`。也支持 `[headers]` 附加请求头。
自检只认 `config/llm.toml`（或 `ARV2_LLM_CONFIG` 指向的文件），api_key 是占位符时会
直接提示去填，不会发请求。

Restate 服务端在本机需要走 WSL（无 Windows 二进制）。2026-12-10 已在 WSL 用
Restate 1.8.1 + restate-sdk 1.6.0 跑通真实 5 步与 kill -9 恢复，完整命令见
[docs/10-restate-adapter.md](docs/10-restate-adapter.md) §5，记录见
[docs/reports/restate-e2e.log.md](docs/reports/restate-e2e.log.md)：

```bash
# WSL 内：起服务端与 endpoint（两条长驻命令）
/root/restate/restate-server-x86_64-unknown-linux-musl/restate-server --base-dir /root/restate/data --no-logo
cd /mnt/e/workspace/full-stack/agent-runtime-v2
ARV2_DATABASE_URL=sqlite:////root/restate/audit.db /root/arv2-venv/bin/python -X utf8 \
  scripts/restate_serve.py --host 127.0.0.1 --port 9080 --db /root/restate/audit.db
# 注册（必须 use_http_11）后调用
curl -sS -X POST http://127.0.0.1:9070/deployments -H 'content-type: application/json' \
  -d '{"uri":"http://127.0.0.1:9080","use_http_11":true}'
scripts/restate_wsl.sh run run_demo "调研 Restate"
scripts/restate_crash.sh     # kill -9 endpoint 后由 Restate 重放
ARV2_RESTATE_APPROVAL=1 scripts/restate_serve.py ...   # 审批模式
scripts/restate_approval.sh run_approval_2 "Python 官方教程 入门" approved
```

## 文档索引

| 文档 | 内容 |
|---|---|
| [docs/00-overview.md](docs/00-overview.md) | 一页纸：问题、边界信封、非目标 |
| [docs/01-architecture.md](docs/01-architecture.md) | 分层、调用时序、模块职责 |
| [docs/02-event-model.md](docs/02-event-model.md) | 事件表、不变量、恢复伪码 |
| [docs/03-restate-mapping.md](docs/03-restate-mapping.md) | 四个映射 + 双写陷阱 + source of truth |
| [docs/04-mvp-plan.md](docs/04-mvp-plan.md) | M0–M9 工作分解与验收标准 |
| [docs/05-benchmark.md](docs/05-benchmark.md) | 评测口径：任务集、打分器、harness 对比 |
| [docs/06-env-windows.md](docs/06-env-windows.md) | 本机限制与绕行方案 |
| [docs/07-decisions.md](docs/07-decisions.md) | 决策清单（含 v1 已验证的 ADR-001~004） |
| [docs/08-migration-from-v1.md](docs/08-migration-from-v1.md) | 哪些代码搬、哪些改、哪些退役 |
| [docs/09-dev-plan.md](docs/09-dev-plan.md) | 十轮开发计划、契约与进度记录 |
| [docs/10-restate-adapter.md](docs/10-restate-adapter.md) | Restate 适配层映射、已测边界与未验证项 |
| [docs/11-acceptance.md](docs/11-acceptance.md) | 六条需求逐条验收证据与复现命令 |
| [docs/13-code-review.md](docs/13-code-review.md) | 全量代码审查：已修缺陷、验证结果与残余风险 |
| [docs/benchmark-report.md](docs/benchmark-report.md) | 离线 harness 对比报告（脚本生成，含口径与限制） |

## 已知限制（不是"待办清单"，是当前事实）

- **Restate 服务端已做端到端、kill -9、审批通过/拒绝、30 分钟长跑、长任务中途崩溃**：
  真实 5 步、崩溃恢复、`approve` shared handler、6×300 秒慢工具长任务与 720 秒处
  kill -9 的恢复均已通过（`run_restate_5`、`run_crash_1796918788`、
  `run_approval_2/3`、`run_long_30min2`、`run_long_crash`），记录见
  [docs/reports/restate-e2e.log.md](docs/reports/restate-e2e.log.md)、
  [docs/reports/restate-long-30min.log](docs/reports/restate-long-30min.log)、
  [docs/reports/restate-long-crash.log](docs/reports/restate-long-crash.log)。
- **没有接真实模型**：`LLMPlanner` 只接受注入的 `llm` 回调；CLI 默认用脚本规划器。
  评测对比里两个 adapter 是同一实现的两种 harness 变体，**不是两个模型**。
- **30 分钟证据分两套**：本地 durable 内核（`scripts/long_task.py`，1800 秒）
  与真实 Restate（`run_long_30min2`，1815 秒；`run_long_crash` 中途 kill -9 后
  1934 秒完成）。两者都证明“同一状态机 + 崩溃重放 + 副作用去重”，前者不依赖
  Restate 服务端。
- **单实例边界**：SQLite WAL、进程内并发 v1；多 worker / 多实例不在本期范围（见 docs/07）。
- **Windows 控制台编码**：读中文输出时加 `-X utf8`，否则按 GBK 解码会花屏（文件本身是 UTF-8）。
- **MCP 已用官方参考 server 冒烟**：`npx @modelcontextprotocol/server-everything`
  发现 16 个工具并成功调用 `echo`（`scripts/mcp_smoke.py`，记录
  [docs/reports/mcp-smoke.log.md](docs/reports/mcp-smoke.log.md)）；企业内网
  MCP server 的鉴权、SSE/HTTP 传输与分页仍未在真实服务上验证。

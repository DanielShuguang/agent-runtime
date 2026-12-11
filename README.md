# Agent Runtime

一个可恢复、可审计、可评测的 Agent 执行运行时：任务被拆成计划步骤，每一步的
意图与结果都写入哈希链账本；工具只经网关调用；进程崩溃后按账本恢复；审批挂起
不占算力；同一套运行时可以用不同 harness 做对比评测。

## 解决什么问题

长任务（30 分钟以上）在真实环境里会遇到四类事故：

1. **进程崩溃**：邮件发出去了，但状态没落盘，恢复后重复发；
2. **越权**：模型自己决定调用哪个工具，绕过了用户/组织/角色边界；
3. **黑盒**：事后说不清"这一步到底执行了没有"；
4. **不可比**：换了模型或框架，效果无法量化。

本项目的回答是三条硬约束：

- **执行真相与审计真相分离**：执行状态由 durable 内核（本地 journal 或 Restate）决定，
  审计账本只做单向补记，永不参与控制流；
- **所有副作用两阶段**：先写 `tool.intent`（含内容哈希幂等键），再执行，再写
  `tool.result`；恢复时以账本判定"是否已发生"；
- **工具只走网关**：白名单 + 角色 + 超时 + 幂等 + 审计，缺一不可。

## 核心能力

| 能力 | 实现位置 | 验证方式 |
|---|---|---|
| 30 分钟以上长任务、崩溃恢复 | `runtime/local.py`、`runtime/restate_app.py` | `scripts/long_task.py`、`scripts/soak.py`、Restate 崩溃演练 |
| MCP 工具与技能包 | `tools/mcp.py`、`runtime/skills.py` | `tests/test_mcp.py`、`tests/test_skills.py`、`scripts/mcp_smoke.py` |
| 长期记忆（按组织/用户隔离） | `memory/store.py` | `tests/test_memory.py` |
| 中断恢复与人工审批 | `audit/durable.py`、`runtime/gates.py` | `tests/test_runtime.py` 崩溃/审批用例 |
| 用户权限隔离 | `tools/permissions.py`、`tools/gateway.py` | `tests/test_tools.py` |
| 量化对比（模型 × harness） | `eval/` | `agent-runtime bench`、`scripts/bench_matrix.py` |

边界信封（单实例）：≤50 用户 / 1 组织 / ≤10 工具或 ≤3 MCP server / 单任务
≤100 步、≤2 小时 / 每日 ≤2000 任务。

## 架构

```
CLI / Python API / Restate HTTP
        │
        ▼
runtime/workflows.py      计划 → 每步 intent/call/result → 完成/失败
        │  ├─ runtime/steps.py     参数解析、$from、错误分类
        │  ├─ runtime/gates.py     审批 durable promise
        │  └─ runtime/planner.py   确定性计划 / LLM 计划
        ▼
tools/gateway.py          白名单 + 角色 + 超时 + 幂等 + 去重
        │
        ▼
tools/builtin.py · tools/mcp.py      真实副作用
        │
        ▼
audit/ledger.py           哈希链审计（只追加，不参与控制流）
audit/durable.py          本地 journal / 信号（可替换为 Restate）
```

两个真相：
- **执行真相**：durable 内核的 journal，决定重放走哪条路径；
- **审计真相**：哈希链账本，决定"发生过什么"，可独立校验。

## 快速开始

### 前置条件

| 项 | 要求 |
|---|---|
| Python | 3.11+（本机验证 3.12 / 3.14） |
| 系统 | Windows 10+、Linux、macOS、WSL2 均可 |
| Docker / Restate | 可选；不装也能跑本地 durable 内核 |
| Node.js + npx | 可选；只在使用 stdio MCP server 时需要 |

### Windows（PowerShell）

```powershell
pwsh scripts/bootstrap.ps1
.\.venv\Scripts\agent-runtime.exe doctor --check-restate
.\.venv\Scripts\agent-runtime.exe useradd --name 演示用户 --role operator `
    --db .data\demo.db --users-file .data\users.json
# 复制输出的 token，然后：
.\.venv\Scripts\agent-runtime.exe run "Python 官方教程 入门" `
    --token <token> --db .data\demo.db --users-file .data\users.json
```

### Linux / macOS

```bash
bash scripts/bootstrap.sh
source .venv/bin/activate
agent-runtime doctor --check-restate
agent-runtime useradd --name 演示用户 --role operator --db .data/demo.db \
    --users-file .data/users.json
agent-runtime run "Python 官方教程 入门" --token <token> \
    --db .data/demo.db --users-file .data/users.json
```

### WSL

```bash
cd /mnt/e/workspace/agent-runtime      # 换成你的项目路径
bash scripts/bootstrap.sh
.venv/bin/agent-runtime doctor
```

WSL 下建议把项目放在 Linux 文件系统（`~/src/...`）以获得更好的 SQLite 性能；
放在 `/mnt/*` 时避免多进程同时写同一个库。

### 不装依赖直接跑

项目只依赖标准库，临时试用可以跳过安装：

```bash
PYTHONPATH=src python -m agent_runtime.cli plan --task "演示任务"
# Windows: $env:PYTHONPATH="src"; python -m agent_runtime.cli plan --task "演示任务"
```

## 配置

优先级：**真实环境变量 > `.env` > 内置默认值**。`agent-runtime init` 会生成
`.env`（已被 `.gitignore` 忽略），模板见 `.env.example`。

| 变量 | 默认值 | 说明 |
|---|---|---|
| `ARV_DATABASE_URL` | `sqlite:///./.data/audit.db` | 账本库；SQLite URL 或 Postgres URL（接口预留） |
| `ARV_ORG_ID` | `default` | 默认组织 |
| `ARV_RESTATE_URL` | `http://localhost:8080` | Restate ingress（可选） |
| `ARV_RESTATE_ADMIN_URL` | `http://localhost:9070` | Restate admin（注册/健康检查） |
| `ARV_STEP_TIMEOUT_S` | `300` | 单步超时 |
| `ARV_APPROVAL_TIMEOUT_S` | `86400` | 审批挂起上限，超时自动拒绝 |
| `ARV_USERS_FILE` | `.data/users.json` | CLI 用户表 |
| `ARV_SKILLS_DIR` | `./skills` | 技能包目录（可选） |
| `ARV_LLM_CONFIG` | `config/llm.toml` | 模型配置（可选） |
| `ARV_SMTP_HOST` 等 | 空 | 不配置时邮件写 `.data/outbox` |

`ARV_ENV_FILE` 可指定其他 `.env` 路径，便于多环境切换。

## 常用命令

```text
agent-runtime init                       生成 .env/.data/模型配置（幂等）
agent-runtime doctor [--check-restate]   环境、配置来源、数据库目录、信封
agent-runtime plan --task "任务"          只生成计划
agent-runtime run "任务" --token ...     认证后执行（同步，本地内核）
agent-runtime approve <run> <step> ...   批准/拒绝等待中的步骤
agent-runtime inspect <run> [--events]   查看状态与事件
agent-runtime verify <run>               校验哈希链
agent-runtime useradd --name 张三 --role operator --users-file .data/users.json
agent-runtime bench [--limit N]          离线评测并输出 Markdown
agent-runtime llm-check                  检查模型配置与连通性
```

审批提示会直接给出可复制的完整命令；`run` 必须带 `--token`（`useradd` 输出的令牌只显示一次）。

## 接真实模型（可选）

```bash
cp config/llm.example.toml config/llm.toml
# 编辑 api_key / model / base_url
agent-runtime llm-check
agent-runtime plan --task "把这份调研整理成三条结论" --llm-config config/llm.toml
```

支持任意 OpenAI 兼容接口（DeepSeek、OpenAI、通义、Ollama 等）。密钥只从配置
文件或环境变量读取，不会进入日志；`config/llm.toml` 已被忽略。

## 接 Restate（可选）

本地 durable 内核不依赖任何服务端即可完成崩溃恢复与审批。需要"进程被杀也能
零恢复成本"时再启用 Restate：

```bash
docker compose -f deploy/restate/docker-compose.yml up -d
# 或使用原生二进制（Linux/macOS；Windows 走 WSL）
curl -X POST localhost:9070/deployments -H 'content-type: application/json'   -d '{"uri":"http://127.0.0.1:9080","use_http_11":true}'
```

endpoint 用 `scripts/restate_serve.py` 启动，详见
[docs/10-restate-adapter.md](docs/10-restate-adapter.md)。真实服务端上的 30 分钟
长跑、中途 `kill -9`、审批通过/拒绝实测记录在 `docs/reports/`。

Windows 上更推荐 Podman：Restate 与 endpoint 跑在同一个 pod 里，一条命令启动
（PowerShell，已验证 Podman 6.2.1 + WSL 3.0.5）：

```powershell
.\scripts\restate_podman_win.ps1 up
.\scripts\restate_podman_win.ps1 register
```

详见 [docs/06-environments.md](docs/06-environments.md) 的 D 节。

## 接入 DSH / MCP（可选）

本项目自带一个 stdio MCP server，可以直接被 DeepSeek Harness、Claude Desktop 等
宿主当作工具集使用，共暴露 13 个工具：`runtime_run`、`runtime_submit`、
`runtime_execute`、`runtime_cancel`、`runtime_inspect`、`runtime_approve`、
`runtime_verify`、`runtime_events`，以及记忆与技能的 `runtime_memory_*`、
`runtime_skills_*` 五个工具；同时提供 run/技能两类 resources 与技能 prompts：

```bash
python -m agent_runtime.mcp_server --db ./.data/mcp.db
```

在 DSH 的 profile patch 里插入 `@deepseek-ai/dsh-mcp-client` 一行即可接入；Windows
上要显式传 `SYSTEMROOT`、`PATH` 等系统变量，否则搜索引擎会失败；设置
`ARV_MCP_LLM_CONFIG=config/llm.toml` 后 MCP 的 `runtime_run` 也使用真实模型。配置示例、工具表
与安全边界见 [docs/14-mcp-server.md](docs/14-mcp-server.md)，仓库内
[dsh/agent-runtime-mcp/](dsh/agent-runtime-mcp/) 是可分发的 patch。

## 目录

```text
src/agent_runtime/
  domain/       事件与折叠（纯函数）
  audit/        账本、数据库、journal、副作用去重
  runtime/      工作流、步骤、审批、规划器、本地内核、Restate 适配
  tools/        网关、内置工具、MCP、权限
  memory/       长期记忆
  eval/         任务集、打分器、harness 对比
scripts/        跨平台启动、演练、评测脚本
docs/           设计、事件模型、决策、验收、审查
tests/          契约/集成/崩溃/并发/安全回归
```

## 质量

```bash
bash scripts/dev.sh          # ruff + 全量 pytest
.venv/bin/python -m pytest -o addopts="" -q
```

当前基线：**242 项测试**、ruff 全绿；含真实子进程崩溃、并发账本、SSRF/头注入、
MCP 环境隔离、边界信封与时长预算等回归用例。

## 已知边界

- 单实例设计；多副本/多 worker 不在当前范围。
- 信封七条均已接入执行点，但用户/组织/每日配额是单进程内“先查后写”，多实例下不保证严格。
- 工具超时属于"未知态"：调用可能已成功但结果未落账，生产接入应给工具补查询接口。
- MCP 工具默认不强制审批，审批与否由计划与角色决定（见 docs/11 订正）。
- 默认不接真实模型；`bench` 的两个 adapter 是同一实现的两种 harness 变体。
- Restate 入口目前只做鉴权与时长预算，用户/组织/每日配额仍只在本地内核强制。

## 文档

| 文档 | 内容 |
|---|---|
| [docs/00-overview.md](docs/00-overview.md) | 问题、取舍、边界 |
| [docs/01-architecture.md](docs/01-architecture.md) | 分层与生命周期 |
| [docs/02-event-model.md](docs/02-event-model.md) | 事件与不变量 |
| [docs/03-restate-mapping.md](docs/03-restate-mapping.md) | 四个映射与双真相 |
| [docs/04-mvp-plan.md](docs/04-mvp-plan.md) | 工作分解与里程碑 |
| [docs/05-benchmark.md](docs/05-benchmark.md) | 评测口径 |
| [docs/06-environments.md](docs/06-environments.md) | 多系统环境与故障排查 |
| [docs/07-decisions.md](docs/07-decisions.md) | 决策清单 |
| [docs/09-dev-plan.md](docs/09-dev-plan.md) | 开发轮次与契约 |
| [docs/10-restate-adapter.md](docs/10-restate-adapter.md) | Restate 适配与实测 |
| [docs/11-acceptance.md](docs/11-acceptance.md) | 需求验收证据 |
| [docs/13-code-review.md](docs/13-code-review.md) | 代码审查与残余风险 |
| [docs/14-mcp-server.md](docs/14-mcp-server.md) | 作为 MCP Server 接入宿主 |
| [docs/15-p0-fixes.md](docs/15-p0-fixes.md) | P0 缺口修复记录（记忆/技能入口、信封、Restate 鉴权） |
| [docs/16-p1-delivery.md](docs/16-p1-delivery.md) | P1 交付：真实模型、取消、原子配额、用量成本、MCP 资源 |
| [docs/benchmark-report.md](docs/benchmark-report.md) | 评测报告 |

## 许可证

本项目采用 [MIT 许可证](LICENSE)，Copyright (c) 2026 Daniel Hu。

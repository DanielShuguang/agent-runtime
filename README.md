# agent-runtime-v2

企业级 Agent Runtime —— 基于 Restate 持久化执行底座重建。

**状态：骨架（Skeleton，已验证可跑）。** 决策、接口、文档已就位；业务实现待填。
骨架自检：14 个契约测试通过、`ruff` 无告警、三个 CLI 子命令可跑。
从哪里继续：见 [HANDOFF.md](HANDOFF.md)。为什么重建：见 [docs/07-decisions.md](docs/07-decisions.md)。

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
| 1 | 运行 30 分钟以上 | `runtime/workflows.py` + `runtime/steps.py` | 一个 ≥30 min 任务跑完；中途 `kill -9` 不丢上下文 |
| 2 | MCP / Skills | `tools/mcp.py` + `tools/gateway.py` | 接真实 MCP server，工具清单动态加载，调用只经网关 |
| 3 | 长期记忆 | `memory/store.py` | 先事实表 + 会话摘要，按 `user_id` 分区；每条可溯源到事件 |
| 4 | 中断恢复 | Restate journal + `audit/ledger.py` | 重放不重执行；审计事件只追加一次 |
| 5 | 用户权限隔离 | `config.py` + `tools/gateway.py` + 按用户凭据 | 越权工具调用被网关拒绝并留痕 |
| 6 | Benchmark 量化 | `eval/runner.py` + `eval/scorers.py` | 同一任务集，≥2 模型 × ≥2 harness 出对比表 |

## 目录

```
agent-runtime-v2/
├── docs/                     决策与设计（先读 00 → 01 → 03）
│   └── adr/                  架构决策记录
├── src/agent_runtime_v2/
│   ├── config.py             信封参数（用户数/工具数/任务上限）
│   ├── domain/               事件模型与状态投影（纯函数，无 IO）
│   ├── audit/                审计账本：write-through，哈希链，可重建
│   ├── runtime/              Restate workflow / step / 审批闸门 / planner
│   ├── tools/                统一 invoke 网关、内置工具、MCP 适配
│   ├── memory/               长期记忆（事实表 + 摘要，按用户分区）
│   └── eval/                 评测 runner 与打分器
├── scripts/                  起服务、跑 demo、崩溃演练
└── tests/                    契约测试（骨架阶段即可运行）
```

## 快速开始（骨架态）

```powershell
cd E:\workspace\full-stack\agent-runtime-v2
pwsh scripts/dev.ps1                      # 建 venv + 装 pytest + 跑契约测试
# 或手动
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\python.exe -m pytest -q
```

三个可用的命令（不连 Restate、不连模型）：

```powershell
.\.venv\Scripts\python.exe -X utf8 -m agent_runtime_v2.cli doctor       # 环境 + 信封 + 工具清单
.\.venv\Scripts\python.exe -X utf8 -m agent_runtime_v2.cli plan --keys  # 5 步计划 + 幂等键预览
.\.venv\Scripts\python.exe -X utf8 -m agent_runtime_v2.cli ledger-demo  # 事件折叠 + 哈希链校验
```

`Windows` 下注意 `-X utf8`，否则控制台按 GBK 解码中文会花屏。装好后也可直接用入口 `arv2 doctor`。

Restate 服务端在本机需要走 WSL（无 Windows 二进制），见 [docs/06-env-windows.md](docs/06-env-windows.md)。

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

## 已知阻塞

- Restate 官方发布只含 `darwin` 与 `linux-musl`，**没有 Windows 二进制**；本机有 WSL2 Ubuntu，服务端跑在 WSL。
- 本机未安装 Docker（可作为备选路径）。
- Python SDK 在 3.14 上的可用性尚未在本机验证（骨架阶段未引入依赖）。

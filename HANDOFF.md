# HANDOFF —— 从这里继续

> 这份文档是给"切到本目录继续开发的 agent 会话"看的。
> 读完它 + `docs/00-overview.md` + `docs/03-restate-mapping.md` 就能接手，不需要读历史对话。

## 你看到的是什么

一个**骨架**：目录、接口、契约、决策文档齐全，业务实现是 `NotImplementedError`。

但骨架本身**已验证可跑**（2026-12-10）：

| 检查项 | 结果 |
|---|---|
| `pytest` | 14 个契约测试通过（哈希链/篡改检测/I1·I4·I5·I6·I7·I8/计划校验/幂等键纯度） |
| `python -m agent_runtime_v2.cli doctor` | 正常打印环境 + 信封 + 工具清单 |
| `... cli plan --keys` | 输出 5 步计划与 4 个确定性幂等键 |
| `... cli ledger-demo` | 8 条事件折叠成 `completed`，哈希链校验通过 |
| `ruff check src tests` | 无告警（line-length 100，target py311） |

## 项目要解决什么（一句话）

让 Agent 连续跑 30 分钟以上：不丢上下文、不重复副作用、不越权，且能横向对比模型与 Harness。

**边界信封（不能超，超了就是另一个项目）**：≤50 用户、单组织、≤10 工具或 ≤3 个 MCP server、
单任务 ≤100 步且 ≤2 小时、日任务 ≤2000、单实例（1 个 Restate + 1 个 worker + 1 张审计库）。

## 环境事实（本机，2026-12-10 核实）

| 项 | 值 |
|---|---|
| OS | Windows 11 |
| Shell | PowerShell 7.7.1（**注意：本 harness 的 `bash` 工具实际执行的是 PowerShell**，POSIX 写法 `mkdir -p /e/...` 会误建 `E:\e\...`，务必用 `pwsh` 工具与 Windows 路径） |
| Python | 3.14.7，`py` 启动器即可用；`pip` 26.2.1 |
| WSL | 有 Ubuntu（`wsl -l -q` 可见） |
| Docker | **未安装** |
| Restate | 未安装；官方 v1.8.1 只发 darwin/linux-musl，**无 Windows 二进制** → 走 WSL |
| 网络 | pypi / github 可直连（HTTP 200） |
| 项目根 | `E:\workspace\full-stack\agent-runtime-v2` |
| v1 参考实现 | `E:\workspace\full-stack\agent-runtime`（1672 行，可跑，作为语义参考与对照） |

## 开工顺序（五步，每步都有验收）

| 步 | 做什么 | 验收标准 | 对应需求 |
|---|---|---|---|
| S1 | WSL 里起 Restate，Windows 侧连通 | `curl localhost:9070/health` 返回 healthy；服务能注册 | 基础 |
| S2 | 把 `web_search` 包进 `restate.run()`，一个最小 workflow 跑通 | 中途 `kill -9` worker，重启后**不重新调用**，日志显示 replay | 1、4 |
| S3 | 审计账本 write-through：从 Restate 回调 append 事件 | `kill -9` 前后事件数恰好一次；`verify_chain()` 通过 | 4 |
| S4 | 审批闸门：durable promise + signal | 挂起期间 worker 不占 CPU；批准后继续；拒绝则终止 | 1、5 |
| S5 | MCP：接一个真实 server，清单动态加载 | 工具列表来自 server 而非硬编码；调用只经 gateway | 2 |

S1–S3 是"能不能成立"的关键路径，约 1.5–2 天；S4–S5 各半天。

## 必须遵守的约定（违反会破坏第 4、6 条需求）

1. **执行真相与审计真相分离**：Restate journal 负责"发没发出去"，审计库负责"谁批准了什么"。
   两者**不能都是权威**，否则就是 dual-write，恢复时必然对不上。详见 `docs/03-restate-mapping.md`。
2. **工具调用只走 `tools/gateway.py`**，不允许任何模块直接 `await tool()`。幂等键必须确定性
   （`call_key(run_id, step_id, tool, canonical_args)`），否则重放时会重复。
3. **审计事件只在 Restate 的 durable 回调里 append**，不在业务路径里另写一次。
4. **`domain/` 保持纯函数、零 IO**：`fold(events) -> RunState` 必须可离线重算，这是评测与调试的基础。
5. **TODO 都带 `[Mx]` 前缀**，与 `docs/04-mvp-plan.md` 的工作包编号对应。

## 下一步（用户已批准的）

本轮只做**骨架 + 文档**（已完成并验证，见上表）。下一次开工从 S1 开始。
建议第一步先跑 `pwsh scripts/crash-drill.ps1`——它做三件前置检查（venv / WSL Ubuntu / Restate 健康），
再照着 `docs/06-env-windows.md` 在 WSL 里起 Restate，确认能连通后再写业务代码。

## 常见坑（v1 踩过，别重踩）

- 工具参数必须是"参数名 → 值"的字典，`{"$from": ...}` 这类引用**只能作为某个参数的值**，不能整体替换 args。
- 崩溃注入点要放在**真正产生副作用之前/之后**，放错位置会导致测试假通过（v1 曾把 `after_effect` 放在缓存写之后，结果测不出幂等重放）。
- 从 SQLite/JSON 里查字段请用 `json_extract`，不要假设列存在。
- Windows 下 PowerShell 管道/重定向在某些沙箱模式下会因命名管道被拒而失败；本会话已是 full access，正常。

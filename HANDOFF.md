# HANDOFF —— 从这里继续

> 给"切到本目录继续开发的 agent 会话"看的。读完它 + `docs/00-overview.md` + `docs/09-dev-plan.md`
> + `docs/11-acceptance.md` 就能接手，不需要读历史对话。

## 你看到的是什么

一个**已实现的 MVP**（不是骨架了）：本地 durable 内核 + 审计哈希链 + 工具网关 / MCP / 技能包 +
长期记忆 + 审批闸门 + 评测矩阵，全部有测试与演练脚本。六条需求逐条证据在 `docs/11-acceptance.md`。

骨架阶段（2026-12-10 上午）的契约测试 14 项仍在，现全量测试约 180 项（数字以 README 为准）。
**Restate 适配层已写、未连真实服务端**；`LLMPlanner` 已写、未接真实模型。这两件是接手后最值得先做的事。

## 项目要解决什么（一句话）

让 Agent 连续跑 30 分钟以上：不丢上下文、不重复副作用、不越权，且能横向对比模型与 Harness。

**边界信封（不能超，超了就是另一个项目）**：≤50 用户、单组织、≤10 工具或 ≤3 个 MCP server、
单任务 ≤100 步且 ≤2 小时、日任务 ≤2000、单实例（1 个 Restate + 1 个 worker + 1 张审计库）。

## 现状（2026-12-10 夜）

| 层 | 状态 | 入口 |
|---|---|---|
| 事件模型与状态投影 | 完成 | `domain/events.py`、`domain/state.py` |
| 审计账本（SQLite、哈希链、重建） | 完成 | `audit/ledger.py`、`audit/db.py` |
| 本地 durable 内核（journal/signal） | 完成 | `audit/durable.py` |
| 工具网关 + 内置工具 + 权限 | 完成 | `tools/gateway.py`、`tools/builtin.py`、`tools/permissions.py` |
| MCP 客户端与适配 | 完成（假 server 验证） | `tools/mcp.py` |
| 技能包 | 完成 | `runtime/skills.py` |
| 长期记忆 | 完成 | `memory/store.py` |
| 审批闸门 | 完成 | `runtime/gates.py` |
| 编排 + 本地运行时 | 完成 | `runtime/workflows.py`、`runtime/local.py` |
| Restate 适配层 | 代码完成，**未连服务端** | `runtime/restate_app.py` |
| LLM 规划器 | 完成，**未接真实模型** | `runtime/planner.py` |
| 评测与对比 | 完成 | `eval/`、`scripts/bench_matrix.py` |
| CLI | 完成 | `cli.py` |

## 环境事实（本机，2026-12-10 核实）

| 项 | 值 |
|---|---|
| OS | Windows 11 |
| Shell | PowerShell 7.7.1（**本 harness 的 `bash` 工具实际执行 PowerShell**，用 Windows 路径；无 heredoc） |
| Python | 3.14.7；`.venv` 已建，`restate-sdk==1.6.0` 已装 |
| WSL | 有 Ubuntu（`wsl -l -q` 可见） |
| Docker | **未安装** |
| Restate | 无 Windows 二进制 → 服务端需 WSL；本会话未启动 |
| 项目根 | `E:\workspace\full-stack\agent-runtime-v2` |
| v1 参考实现 | `E:\workspace\full-stack\agent-runtime` |

## 怎么验证（三条命令）

```powershell
.\.venv\Scripts\python.exe -m pytest -q -o addopts=""
.\.venv\Scripts\python.exe -m ruff check src tests scripts
.\.venv\Scripts\python.exe -X utf8 -m agent_runtime_v2.cli doctor
```

注意 `pytest` 的 `addopts` 里已有 `-q`，再叠 `-q` 不打印汇总，用 `-o addopts=""` 覆盖；
`-o addopts=""` 后仍可加 `-q`。

## 必须遵守的约定（违反会破坏第 4、5、6 条需求）

1. **执行真相与审计真相分离**：durable journal 负责"发没发出去"，审计库负责"谁批准了什么"。
   两者不能都是权威，否则就是 dual-write。见 `docs/03-restate-mapping.md`。
2. **工具调用只走 `tools/gateway.py`**，任何模块不得直接 `await tool()`。幂等键必须确定性
   （`call_key(run_id, step_id, tool, canonical_args)`）。
3. **审计事件只在 durable 回调里 append**（`record_once`），崩溃重放不得重复记账。
4. **`domain/` 纯函数、零 IO**：`fold(events)` 必须可离线重算，这是评测与调试的基础。
5. **中文优先**：文档、注释、提示词、提交信息都是中文；测试名可用英文。
6. **副作用工具必须登记 `side_effect=True`**，并在副作用落库后立刻写 `side_effects` 表。

## 接手后最值得先做的三件事

1. 在 WSL 起 Restate，按 `docs/10-restate-adapter.md` §7 注册端点，跑通 `AgentRun`；
   然后做一次真实 `kill -9` 演练（`scripts/crash-drill.ps1` 已能跑本地的进程崩溃测试，可作对照）。
2. 给 `LLMPlanner` 注入真实模型回调，用 `scripts/bench_matrix.py` 的同一任务集做
   "脚本规划器 vs 模型规划器"对比；报告口径见 `docs/05-benchmark.md`。
3. 把 30 分钟证据从本地内核搬到 Restate 服务端（`scripts/long_task.py` 的流程可复用）。

## 常见坑（都踩过）

- 工具参数必须是"参数名 → 值"的字典，`{"$from": ...}` 只能作为某个参数的值。
- 崩溃注入点要在副作用真正发生之后、结果落账之前；放错会假通过（v1 踩过）。
- `Gateway` 是 `@dataclass(slots=True)`：不能给实例赋值方法，崩溃注入用子类覆写 `invoke`。
- `LocalRuntime.close()` 会关闭共享 `Database`，批量循环里别每条 run 后 close。
- `RunState.pending_approval` 是 property（返回 step_id 字符串），不要当函数调用。
- `state.results` 以 call_key 为键；`step.result` 来自 `step.completed` 的 payload。
- `ruff --fix` 会删掉"已导入但尚未使用"的符号，先写代码再整理导入。
- PowerShell 里跑带中文的 `python -c` 容易因引号/编码炸；改文件用编辑工具，别用内联脚本。
- 读中文控制台输出加 `-X utf8`；文件本身是 UTF-8，花屏只是显示问题。

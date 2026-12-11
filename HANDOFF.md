# 交接说明

> 最后更新：2026-12-11。项目已从零实现并完成全量代码审查，可直接接手。

## 当前状态

| 项 | 事实 |
|---|---|
| 分支 | `feat/agent-runtime-mvp` |
| 测试 | 全量通过（`pytest -o addopts="" -q`），ruff 全绿 |
| 本地内核 | 可用：崩溃恢复、审批、幂等、审计、长期记忆、技能包 |
| Restate | 真实服务端 1.8.1 已验证：5 步、kill -9、审批通过/拒绝、30 分钟长跑、长任务中途崩溃 |
| 模型 | 支持任意 OpenAI 兼容接口；默认不配置，用确定性计划器 |
| 已知边界 | 单实例；配额仅步数强制执行；工具超时未知态；MCP 默认不强制审批 |

## 第一次运行

```bash
bash scripts/bootstrap.sh        # Windows: pwsh scripts/bootstrap.ps1
agent-runtime doctor --check-restate
agent-runtime useradd --name 演示用户 --role operator --db .data/demo.db \
    --users-file .data/users.json          # 记下一次性 token
agent-runtime run "Python 官方教程 入门" --token <token> \
    --db .data/demo.db --users-file .data/users.json
agent-runtime verify <run_id>
```

不装依赖也可以：

```bash
PYTHONPATH=src python -m agent_runtime.cli plan --task "演示任务"
```

## 接手先看什么

1. `README.md`：能力、配置、命令。
2. `docs/02-event-model.md`：事件与 I1–I8 不变量，改任何写入逻辑前必读。
3. `docs/13-code-review.md`：审查发现、已修项与残余风险。
4. `docs/11-acceptance.md`：六条需求各自的复现命令与“什么情况下不成立”。

## 关键路径

| 想改什么 | 文件 |
|---|---|
| 事件类型/摘要 | `src/agent_runtime/domain/events.py` |
| 折叠与不变量 | `src/agent_runtime/domain/state.py` |
| 账本/写入期校验 | `src/agent_runtime/audit/ledger.py` |
| journal/信号 | `src/agent_runtime/audit/durable.py` |
| 执行流程 | `src/agent_runtime/runtime/workflows.py` |
| 单步与 `$from` | `src/agent_runtime/runtime/steps.py` |
| 审批 | `src/agent_runtime/runtime/gates.py` |
| 本地内核 | `src/agent_runtime/runtime/local.py` |
| Restate 适配 | `src/agent_runtime/runtime/restate_app.py` |
| 工具网关/权限 | `src/agent_runtime/tools/gateway.py`、`permissions.py` |
| 内置工具安全 | `src/agent_runtime/tools/builtin.py` |
| MCP | `src/agent_runtime/tools/mcp.py` |
| 长期记忆 | `src/agent_runtime/memory/store.py` |
| 技能包 | `src/agent_runtime/runtime/skills.py` |
| 评测 | `src/agent_runtime/eval/` |
| CLI | `src/agent_runtime/cli.py` |

## 已验证的关键行为

- 子进程在邮件副作用写库后 `os._exit(17)`：恢复后 completed、外部发信 0 次、
  s4 `deduped=True`（`tests/test_runtime.py`）。
- 账本写入期拒绝 I4/I5/I7/I8，非法事件不会落盘（`tests/test_contracts.py`、
  `tests/test_hardening.py`）。
- 真实 Restate：`run_restate_5`（17 事件）、`run_long_30min2`（1815 秒）、
  `run_long_crash`（1934 秒恢复）、审批 `run_hardening_1/3`。
- 30 分钟 4 并发 soak：42,072 run、0 失败（`docs/reports/soak-30min.json`）。

## 踩坑清单

- **Windows 控制台 GBK**：中文输出加 `-X utf8`；文档与源码统一 UTF-8。
- **PowerShell 没有 heredoc**：多行脚本写进 `.ps1`/`.sh` 再执行，不要在命令行拼引号。
- **WSL 与 Windows 端口互不可达**：Restate 与 endpoint 放在同一侧；`localhost`
  转发取决于 WSL 版本。
- **SQLite 文件锁**：不要在 `/mnt/c` 上跑并发写；批量循环不要每次 `close()` 共享
  `Database`。
- **Restate 重放**：控制流只能由 journal 决定，账本只做幂等补记；否则报
  `570 code paths mismatch`。
- **Restate 注册**：HTTP/1.1 endpoint 必须 `"use_http_11": true`。
- **崩溃注入点**：必须在副作用真正发生之后、结果落账之前，否则测试假通过。
- **ruff --fix**：会删掉“已导入但尚未使用”的符号，改代码后先补全再跑。

## 提交习惯

- 提交信息用中文，`type(scope): 摘要`；正文写“改了什么/为什么/怎么验证”。
- 每轮改动先跑 `bash scripts/dev.sh`，再提交。
- 不提交 `.env`、`.data/`、`config/llm.toml`。

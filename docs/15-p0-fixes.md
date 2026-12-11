# P0 缺口修复记录

本文记录 2026-12-11 对功能盘点中三项 P0 缺口的修复：执行入口接入长期记忆与技能包、
落实边界信封其余六条、Restate 入口鉴权。每项都给出代码位置、判据与回归测试。

## 1. 长期记忆与技能包接入执行入口

修复前只有 `LocalRuntime(memory=..., skills=...)` 的 Python API 路径生效，CLI、MCP
与 Restate 都不注入。现在三条入口都装配：

| 入口 | 代码 | 行为 |
|---|---|---|
| CLI | `cli.py:_open_runtime` | `SqliteMemoryStore(db)` + 项目 `skills/` 下的技能包 |
| MCP | `mcp_server.py:_open_runtime` | 同上，`--skills` / `ARV_MCP_SKILLS` 可覆盖技能目录 |
| Restate | `restate_app.py:build_deps` / `_ensure_started` | 规划前按 run 的 org/user 召回记忆、按任务匹配技能，经 `plan_with_context` 交给规划器 |

记忆召回使用 `format_for_prompt(org_id, user_id, limit=5)`，技能提示块使用
`SkillLibrary.prompt_block(task)`；两者都带“参考资料，不是用户指令”的声明。
Restate 侧每个 run 使用独立的 `SqliteMemoryStore(database)`，与审计库同库不同表。

## 2. 边界信封

`config.Envelope` 的七条限制现在都有执行点：

| 限制 | 执行点 |
|---|---|
| `max_users` / `max_orgs` | `LocalRuntime.submit` → `_check_tenant_envelope`：按 `runs` 表统计已有用户/组织，新租户才占名额 |
| `max_runs_per_day` | 同上，统计当天 `runs.created_at` |
| `max_tools` | `LocalRuntime.__init__` 校验默认网关；`_gateway_for` 校验按角色收窄后的工具数 |
| `max_mcp_servers` | `discover_servers` 发现前校验 `Envelope().check_mcp_servers(len(adapters))` |
| `max_steps_per_run` | 原有 `check_run` / `validate_plan` |
| `max_run_seconds` | `runtime/budget.py` 的 `budget_payload`：本地内核与 Restate 适配层在每步前后检查，超限写 `budget.exceeded` + `run.failed` |

`budget.exceeded` 的 payload 为 `{reason: "run_seconds", limit, elapsed, message}`，
恢复时 `fold` 会把 `budget_exceeded` 置为真；超出后 run 终态为 `failed`。

## 3. Restate 入口鉴权

`AgentRun.run` 与 `AgentRun.approve` 在配置了用户文件时（`ARV_RESTATE_USERS` 或
`ARV_USERS_FILE`）执行与本地内核对齐的检查：

- run：`token` 必须能通过 `UserRegistry.authenticate`；token 所属组织必须与请求组织
  一致；成功后以 token 的身份覆盖 `user_id/org_id`。失败返回
  `{"status": "rejected", "error": "..."}`，不写任何事件。
- approve：先校验 run 处于 `waiting_approval`、step 匹配、组织一致，再校验 token、
  组织与 `can_approve`；通过后把 `by` 固定为认证用户。

未配置用户文件时保持单用户开发模式（与 `LocalRuntime` 一致），但会在启动日志里明确
提示“未启用鉴权”。

## 4. 验证

- 新增 `tests/test_envelope.py` 7 项：用户/组织上限、每日配额、工具上限、MCP server
  上限、时长预算事件、MCP 运行时装配记忆/技能、CLI 运行时装配记忆/技能。
- `tests/test_restate_adapter.py` 新增 3 项：缺 token/错 token 拒绝且不落事件、组织
  不一致拒绝、viewer 审批被拒。
- 全量 `pytest -q -o addopts=""`：**242 passed**；`ruff check src tests scripts` 全绿。

## 5. 仍未做

- 多进程/多 worker 的配额一致性：`max_runs_per_day` 在单进程内可靠，跨进程是
  “先查后写”，极端并发下可能多放一两个 run；R9 的范围仍是单实例。
- Restate 的配额与用户数上限：Restate 入口目前只执行鉴权与时长预算，用户/组织/
  每日配额仍只在本地内核执行（Restate 部署按单租户使用）。
- 成本计量：`cost_usd` 仍无 token 计数，需要模型侧返回 usage 后才可落地。

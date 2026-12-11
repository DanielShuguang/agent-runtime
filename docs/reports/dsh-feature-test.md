# DSH 连接功能点测试报告

- 时间：2026-12-11
- 环境：Windows 11，DSH 通过 stdio MCP 连接 `agent-runtime-mcp`
- 审计库：`.data/mcp-dsh.db`（DSH 连接）；`.data/auth.db` + `.data/users.json`（令牌模式）
- 结论：7 个 MCP 工具与审批、鉴权、跨进程恢复路径可用；发现并修复 7 个问题

## 测试矩阵

| 功能点 | 操作 | 结果 |
| --- | --- | --- |
| 正常执行 | `runtime_run("Java 入门教程")` | completed，5/5 步，17 事件（`run_b2dcf450b68d`） |
| 先提交后执行 | `runtime_submit` → `runtime_inspect` → `runtime_execute` | queued(1 事件) → completed(17 事件)，`run_482de96eced8` |
| 审批通过 | `runtime_run(approval=true)` → `runtime_approve(approved)` | waiting(13) → completed(19)，`run_e873ba6fb93b` |
| 审批拒绝 | 同上，decision=rejected | cancelled，s4 failed，15 事件，`run_11cafd30c440` |
| 跨进程恢复 | DSH 中 waiting，另起 CLI 进程 `approve` | completed(19)，重放 s1–s3 未重复调用工具，`run_59899b3448de` |
| MCP 进程崩溃恢复 | waiting(13) 时杀掉 MCP server，重启后在同一 DSH 会话批准 | completed(19)，tool_calls=4，未重复调用工具，`run_3c2034ea129b` |
| 幂等执行 | 对 completed 的 run 再次 `runtime_execute` | 仍 completed、17 事件，未新增事件 |
| 重复 run_id | 同一 run_id 换任务提交；同任务重试 | 换任务报 `run_id 已存在且任务内容不同`；同任务返回原 run_id（幂等） |
| 未知 run | inspect / verify / events / execute | 均返回 `run 不存在：...`（修复前 inspect 伪造 queued、verify 返回 ok=true） |
| 非法参数 | decision=maybe、limit=0、空 task、缺 run_id | 均返回中文参数错误 |
| 令牌鉴权 | 无 token / 错误 token | `token 无效或缺失`；有效 token 运行时 user_id 取注册表身份 `user_6410bd` |
| 角色限制 | viewer 令牌发起含发信任务 | 在审批前失败：`用户 ... 无权调用工具 send_email（步骤 s4），任务未执行`（5 事件，0 次工具调用） |
| viewer 审批 | viewer 令牌批准 | `user_500f51 角色 viewer 无权审批` |
| 事件条数 | `runtime_events(limit=1)` | 返回最后 1 条；limit=0/201/非整数报错 |
| Restate/Podman | podman pod `arv` 运行中，ingress 发起 `run_dsh_check` | completed 17 事件，`podman exec ... verify` 链完整 |
| CLI | `verify`/`inspect` 本地账本 | 通过（控制台中文显示受 GBK 影响，数据正确） |

## 发现并修复的问题

1. **未知 run 伪造状态**：`runtime_inspect("missing")` 返回 queued 空状态，`runtime_verify` 甚至返回 `ok=true`。
   修复：新增 `_ensure_run()`，inspect/verify/events/execute/approve 统一先确认至少一条事件，否则返回 `run 不存在`。
2. **事件条数静默截断**：`limit=999` 被夹到 200，与工具 schema 的 1–200 不一致。
   修复：`_int_arg()` 校验整数与范围，越界直接报参数错误。
3. ** execute 错误前缀重复**：未知 run 返回 `run 不存在：'run 不存在：...'`。
   修复：`_ensure_run` 前置校验，KeyError 分支去掉引号。
4. **领域错误暴露异常类名**：`ValueError: run 当前状态为 completed...`。
   修复：ValueError/PermissionError 只返回中文原因，未知异常保留类名并打印堆栈到 stderr。
5. **审批后才发现无权调用**：viewer 发起含 `send_email` 的任务，批准后才因权限失败，审批人误以为批准会生效。
   修复：`_denied_steps()` 在审批之前按角色校验计划中的工具，提前落 `step.failed` + `run.failed`，原因明确。
6. **重复 run_id 静默丢弃任务**：`submit(run_id=已存在)` 直接复用旧 run，第二次任务被丢掉。
   修复：同一 run_id 仅在任务内容相同时幂等返回，换任务报 `run_id 已存在且任务内容不同`。
7. **测试覆盖缺口**：补充未知 run、limit 校验、非等待状态审批、viewer 提前失败等用例（`tests/test_mcp_server.py`、`tests/test_runtime.py`）。

## 已知边界

- viewer 无法完成内置脚本计划中的发信步骤，这是权限设计的预期结果；现在改为提前失败，不再走到审批。
- DSH 的 MCP server 是常驻子进程，修改 `mcp_server.py` 后需要杀掉 `python -m agent_runtime.mcp_server` 进程（或重启 DSH）才会加载新代码。
- 令牌模式通过 `ARV_MCP_USERS` 启用；未配置时为单用户开发模式，审批人固定为 `mcp_operator`。

## 回归结果

- `pytest -q -o addopts=""`：228 passed
- `ruff check src tests scripts`：All checks passed

## 第二轮：记忆与技能工具

在原有 7 个工具之外新增 5 个工具：`runtime_memory_remember`、`runtime_memory_recall`、
`runtime_memory_forget`、`runtime_skills_list`、`runtime_skills_match`。

| 场景 | 调用 | 结果 |
|---|---|---|
| 写入记忆 | remember `常用语言=Python`（dsh-user） | ok |
| 召回记忆 | recall `query=语言` | 1 条，tags `[偏好]` |
| 跨用户隔离 | recall（alice） | 0 条 |
| 删除记忆 | forget `常用语言` | ok；再召回 0 条 |
| 技能清单 | skills_list | 1 个技能 `web-research` |
| 技能匹配 | skills_match `帮我调研 Restate` | 1 个命中，返回带“参考指令”声明的提示词 |
| 无命中 | skills_match `写一段代码` | 0 个 |

修复/加固：召回默认覆盖全部 scope（`scope` 只作分类，不改变按用户隔离）；
`scope` 非法、`confidence` 越界、`tags` 类型错误均返回中文参数错误；
技能目录不存在时返回空列表与提示，而不是报错。

回归：`pytest -q -o addopts=""` → **232 passed**；`ruff check src tests scripts` 全绿。

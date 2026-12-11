# 作为 MCP Server 接入 Agent 宿主

`agent_runtime.mcp_server` 把运行时包装成一个 **stdio MCP server**，让任何支持
MCP 的宿主（DeepSeek Harness、Claude Desktop、自研 Agent 等）直接调用本项目的
`run / inspect / approve / verify`，而不需要为宿主单独写适配代码。

> 这里的方向是"本项目对外提供 MCP 工具"；"本项目作为客户端调用别的 MCP
> server"是另一件事，见 [docs/04-mvp-plan.md](04-mvp-plan.md) 的 M2 工作包。

## 协议与启动

- 传输：stdio，逐行 JSON-RPC 2.0；`stdout` 只写协议消息，日志走 `stderr`。
- 协议版本：`2024-11-05` / `2025-03-26` / `2025-06-18`（回显客户端版本）。
- 支持 `initialize`、`notifications/initialized`、`ping`、`tools/list`、`tools/call`、
  `resources/list`、`resources/read`、`prompts/list`、`prompts/get`。
- 纯标准库实现，不依赖 MCP SDK。

```bash
python -m agent_runtime.mcp_server --db ./.data/mcp.db
python -m agent_runtime.mcp_server --db ... --users-file .data/users.json
```

安装后也可以直接用入口点：

```bash
agent-runtime-mcp --db ./.data/mcp.db
```

## 工具清单

| 工具 | 作用 | 关键参数 |
|---|---|---|
| `runtime_run` | 提交并执行一个任务 | `task`、`user_id`、`org_id`、`approval`、`token` |
| `runtime_submit` | 只提交，返回 `run_id` | `task`、`run_id`（可选） |
| `runtime_execute` | 执行或恢复已提交任务 | `run_id`、`token` |
| `runtime_inspect` | 状态、步骤、事件数、待审批步骤 | `run_id` |
| `runtime_approve` | 批准/拒绝并立即恢复执行 | `run_id`、`step_id`、`decision`、`note` |
| `runtime_verify` | 校验审计哈希链 | `run_id` |
| `runtime_events` | 查看审计事件（默认最后 20 条） | `run_id`、`limit` |
| `runtime_cancel` | 取消未完成的 run（终态幂等） | `run_id`、`reason` |
| `runtime_memory_remember` | 写入长期记忆（同 key 覆盖） | `key`、`value`、`scope`、`tags`、`confidence` |
| `runtime_memory_recall` | 召回长期记忆，可按关键词过滤 | `query`、`limit`、`scope` |
| `runtime_memory_forget` | 删除一条记忆 | `key` |
| `runtime_skills_list` | 列出已加载技能 | 无 |
| `runtime_skills_match` | 按任务匹配技能并返回提示词片段 | `task`、`limit`（1–10） |

`runtime_run(approval=true)` 会让"发送邮件"步骤进入审批；随后用
`runtime_inspect` 取 `pending_approval`，再调 `runtime_approve`。

记忆与技能默认按 MCP 启动用户隔离（`scope` 只是事实分类，不改变隔离边界）：
未配置 `ARV_MCP_USERS` 时使用
`user_id`/`org_id` 参数（缺省 `dsh-user`/`default`）；配置后必须传 `token`，
身份以注册表为准，忽略传入的 `user_id`。技能目录默认 `./skills`，可用
`--skills` 或 `ARV_MCP_SKILLS` 指向别处；目录不存在时 `runtime_skills_list`
返回空列表并附提示，不报错。

## 资源与提示词

除工具外，server 还暴露两类 MCP 原语：

| 原语 | 名称/URI | 内容 |
|---|---|---|
| resource | `runtime://runs/<run_id>` | run 投影：状态、步骤、工具调用数、待审批 |
| resource | `skill://<name>` | 技能正文（markdown） |
| prompt | `skill-<name>` | 技能提示词，参数 `task` |

`resources/list` 返回最近 30 个 run 与全部技能；`resources/read` 对未知 run 返回
`-32602` 并附 `run 不存在`；`prompts/get` 缺 `task` 参数会报错。资源内容来自审计
库与技能目录，不触发新的模型调用。

## 在 DeepSeek Harness 中配置

DSH 通过 `@deepseek-ai/dsh-mcp-client` 接入 stdio server。编辑
`~/.dsh/profiles/desktop/cordis.patch.yml`（或对应的 profile），追加：

```yaml
- insert:
    - id: agent-runtime-mcp
      name: '@deepseek-ai/dsh-mcp-client'
      config:
        serverName: agent_runtime
        transport: stdio
        command: 'E:\workspace\full-stack\agent-runtime-v2\.venv\Scripts\python.exe'
        args: ['-X', 'utf8', '-m', 'agent_runtime.mcp_server']
        cwd: 'E:\workspace\full-stack\agent-runtime-v2'
        env:
          ARV_MCP_DB: 'E:\workspace\full-stack\agent-runtime-v2\.data\mcp-dsh.db'
          SYSTEMROOT: 'C:\WINDOWS'
          WINDIR: 'C:\WINDOWS'
          COMSPEC: 'C:\WINDOWS\system32\cmd.exe'
          PATH: 'C:\WINDOWS\system32;C:\WINDOWS'
          TEMP: 'C:\Users\<你>\AppData\Local\Temp'
          TMP: 'C:\Users\<你>\AppData\Local\Temp'
          USERPROFILE: 'C:\Users\<你>'
        failOnStartupError: true
```

保存后 DSH 会热加载并启动 server，工具列表里出现
`mcp__agent_runtime__runtime_run` 等七个工具。仓库内的
[dsh/agent-runtime-mcp/cordis.patch.yml](../dsh/agent-runtime-mcp/cordis.patch.yml)
是同一份配置，可作为 bundle 分发。

### Windows 上必须显式传系统环境变量

MCP 宿主通常会清洗子进程环境。本项目用 `urllib` 访问搜索引擎，Python 在
Windows 上依赖 `SYSTEMROOT` 定位证书存储；缺了它会表现为"搜索没有返回结果
（DuckDuckGo 与 Bing 均失败）"。因此 `env` 里至少要有 `SYSTEMROOT`、`WINDIR`、
`COMSPEC`、`PATH`、`TEMP/TMP`、`USERPROFILE`。Linux/macOS 一般不需要额外配置。

## 身份与数据

- 未配置 users 文件：单用户开发模式，`runtime_run` 使用调用方给的
  `user_id/org_id`，审批人固定为 `mcp_operator`（operator 角色）。
- 配置 `--users-file`（或 `ARV_MCP_USERS`）：`runtime_run/submit/execute/approve`
  必须带 `token`，按角色与组织校验；批准需要 operator 及以上。
- 每次工具调用创建独立的 `LocalRuntime`，共用同一个 SQLite 审计库；服务重启后
  可从 journal 恢复未完成步骤。

## 已验证

在 DSH 中实测（2026-12-11）：

```text
runtime_run("Python 官方教程 入门") → status=completed、5/5 步、17 条事件
runtime_verify                      → ok=true、event_count=17
```

完整的功能点矩阵（正常执行、提交/执行、审批通过/拒绝、跨进程恢复、令牌鉴权、
viewer 角色提前失败、未知 run、limit 校验、Podman/Restate 回归）见
[`reports/dsh-feature-test.md`](reports/dsh-feature-test.md)。

回归用例 `tests/test_mcp_server.py` 用子进程走真实 stdio，覆盖初始化、工具列表、
`run+verify`、跨连接审批（13 → 19 条事件）、非法 decision、未知 run 与 limit 校验、
非等待状态审批、未知方法。

## 错误语义

- 未知 run：inspect/verify/events/execute/approve 统一返回
  `run 不存在：<run_id>`（`isError=true`），不再返回空状态或"空链校验通过"。
- `runtime_events` 的 `limit` 必须是 1–200 的整数，越界不会静默截断。
- 领域错误（参数、状态、角色）只返回中文原因；未知异常保留异常类名并写 stderr。
- 计划里出现当前用户角色无权调用的工具时，在**审批之前**落 `step.failed` 与
  `run.failed`，避免"批准后才发现无权执行"。

## 安全边界

- MCP server 继承调用者的权限语义，不做网络鉴权；只应监听本机 stdio，不要暴露成
  公网 HTTP。
- `runtime_approve` 会立即恢复执行；非法 decision 返回 `isError`，不会写坏账本。
- 与 CLI 一样，工具超时属于"未知态"：调用可能已成功但结果未落账。

# 全量代码审查与功能点检测（2026-12-11）

## 1. 范围与方法

- 基线：`86caec1`，184 个测试通过、ruff 全绿。
- 源码约 7.4k 行、测试约 4.2k 行；按层分四组并行审查：审计层、运行时层、工具层、外围层（CLI/评测/记忆/规划器/技能包）。
- 方法：逐行读代码 + 为每个怀疑点写最小复现脚本（`.data/review/` 与临时目录，未入库），**先复现、再判定**；只读审查，修复阶段才改代码。
- 结论分三档：已复现并修复（P0/P1）、确认但接受为残余风险、功能缺口。

审查发现共 50 余条，其中：

| 级别 | 数量 | 处理 |
|---|---|---|
| P0（安全/数据不可读） | 4 类 | 全部修复并加回归测试 |
| P1（一致性/评测失真） | 12 类 | 11 类修复，1 类（Restate 身份鉴权）明确交给部署层并写入文档 |
| P2/P3（健壮性/体验） | 30+ | 高危项修复，其余记录 |

## 2. 已修复的关键缺陷

### 2.1 安全

| 缺陷 | 位置 | 修复 |
|---|---|---|
| SSRF：`fetch_page` 可读内网/云元数据，且自动跟随重定向 | `tools/builtin.py` | 新增 `_validate_fetch_url`：限制 http/https、端口 80/443、拒绝 localhost/内网/链路本地/保留地址，DNS 解析结果逐个校验；重定向逐跳复验；响应上限 2 MB、禁用 gzip 自动解压 |
| MCP 子进程继承全部父环境（API key、SMTP 密码泄漏给第三方 server） | `tools/mcp.py` | `_subprocess_env` 白名单（PATH、代理等），不再 `{**os.environ}` |
| `send_email` 主题可注入 CRLF 头，中文主题在 `sendmail` 时必失败 | `tools/builtin.py` | 拒绝换行；改用 `EmailMessage(policy=SMTP)` + `send_message`；`external_id` 改用 JSON 序列化消除 `\|` 拼接碰撞 |
| 令牌可重复绑定到不同用户，`authenticate` 取首个命中（跨组织身份混淆） | `tools/permissions.py` | `add_user` 拒绝重复令牌摘要 |
| LLM 配置 `repr` 泄漏 api_key、HTTP 错误体回显密钥、远程明文 http | `llm.py` | `field(repr=False)`、`_redact` 错误体、非本机强制 https、拒绝 query/fragment |

### 2.2 数据一致性

| 缺陷 | 位置 | 修复 |
|---|---|---|
| 账本写入不校验 I4/I5/I7/I8：重复事件落盘后，读取永久抛 `InvariantError`，`verify` 仍报健康 | `audit/ledger.py` | 新增 `validate_fold`：每次 append 在事务内先折叠校验，非法事件**写前拒绝**，账本不留毒记录；契约测试同步改为“append 抛错且事件数不变” |
| 审批信号被消费后崩溃 → 已批准被当成“超时拒绝”，且信号可被二次消费 | `audit/durable.py` | 消费与 journal 写入同一事务；`consumed_at IS NULL` 条件更新并检查 rowcount；`promise` 优先读 `promise_payload` |
| 嵌套 `tx()` 触发 SQLite “transaction within transaction”，外层工作丢失 | `audit/db.py` | 嵌套用 SAVEPOINT |
| 同一 run 并发执行无独占权：单进程双实例真双发副作用，双进程重复 claim 使账本永久不可读 | `runtime/local.py`、`workflows.py` | 进程内 run 级 `asyncio.Lock`；claim 冲突不再重复执行；写入期 I8 校验兜住跨进程重复 claim（跨进程仍建议部署层串行，见 §4） |
| 空结果（`{}`/`[]`/`""`）被当成“步骤未完成”，错误归因到被引用步骤 | `runtime/workflows.py` | 结果收集不再按真假值过滤 |
| Restate 下 `$from` 解析失败、async planner 会无限重试且不落失败账 | `runtime/restate_app.py` | 确定性失败落 `run.failed` 后返回；async planner 明确报错 |
| Restate 审批 handler 可预置批准、跨组织不拦 | `runtime/restate_app.py` | 校验 run 存在、必须 `waiting_approval`、step 匹配、org 匹配、`by` 非空 |

### 2.3 评测与 CLI

| 缺陷 | 位置 | 修复 |
|---|---|---|
| 单个任务评分抛错会中止整轮对比 | `eval/runner.py` | 评分单独 try/except，记 0 分与 `scorer_error` |
| 适配器异常时 `audit_complete=True`，审计完整率虚高 | `eval/runner.py` | 异常分支置 False |
| 显式 `recovery_success` 被 `ok` 比例覆盖 | `eval/runner.py` | 显式值优先；未测量显示“—” |
| 随包数据集无 `type`，`score_task` 30 条全失败 | `scorers.py` | 按 answer/patterns/rubric 推断 |
| `exact_match` 缺键时 `{}` vs `{}` 判 1 分 | `scorers.py` | 缺键返回 0 |
| `ARV_DATABASE_URL` 被 `--db` 默认值覆盖 | `cli.py` | 默认改 `None`，统一走 `_db_url` |
| 审批提示缺 `--users-file`、库路径不对，复制即失败 | `cli.py` | 提示带实际 db 与 users-file |
| 计划前向引用、finalize 位置非法到运行期才炸 | `runtime/planner.py` | `validate_plan` 增加 finalize 唯一且最后、引用只能指向更早步骤、禁止自引用、args 必须可稳定 JSON 化 |
| LLM 网络失败不重试、CLI 看不到原因 | `runtime/planner.py` | `llm(prompt)` 纳入重试循环 |

## 3. 验证

```powershell
.\.venv\Scripts\python.exe -m pytest -q -o addopts=""
.\.venv\Scripts\python.exe -m ruff check src tests scripts
```

- 结果：**202 passed**（新增 `tests/test_hardening.py` 18 项），ruff 全绿。
- 新增用例覆盖：嵌套事务、信号重启可读、写入期拒绝非法事件、空结果 `$from`、四类 SSRF、邮件头注入与中文主题、MCP 环境隔离、重复令牌、LLM 脱敏、计划前向引用、CLI 环境变量。
- 原有 184 项全部保持通过。
- 修复后真实 Restate 复跑（WSL，endpoint 25 条事件校验）：`run_hardening_1`（批准）→
  completed、19 条事件、链完整；`run_hardening_3`（拒绝）→ cancelled、16 条事件、
  s4 未执行、审批 `rejected`。说明新增的审批状态校验没有破坏真实路径。
- 30 分钟长跑/崩溃演练的结论不受影响（改动集中在失败路径与校验）。

## 4. 残余风险（明确不修或修不了）

1. **工具超时的“未知态”**：`asyncio.wait_for` 超时后外部调用可能已成功，但账本记为 `step.failed`。彻底解决需要工具侧幂等键 + 查询接口，属于协议级改动；当前用 `send_email` 的确定性 `external_id` 兜底，其它自定义工具需自己实现。
2. **跨进程同一 run 并发**：进程内锁 + 写入期 I8 已能阻止重复 claim 与双发，但两个进程同时执行时仍可能让其中一个收到 `InvariantError`。部署层（API/队列）必须保证同一 run 串行；项目文档已注明。
3. **Restate 审批身份鉴权**：handler 现在校验状态/步骤/组织与 `by` 非空，但“谁可以审批”仍由 ingress/网关负责；Restate 适配层没有接入 `UserRegistry`。单机 CLI 入口有 token+角色校验。
4. **`Envelope` 六项未执行**：`max_users/max_orgs/max_tools/max_mcp_servers/max_runs_per_day/max_run_seconds` 仍只在配置里声明。本期是单实例 MVP，未做组织配额与运行时长熔断。
5. **长时间运行预算**：`BUDGET_EXCEEDED` 事件仍未发出；30 分钟长跑靠外部驱动，不靠运行时熔断。
6. **跨 harness 的审批顺序差异**：Restate 先记 `tool.intent` 再审批，本地相反；拒绝后 Restate 会留一条孤立 intent。审计对账逻辑尚不消费 `orphan_intents`。
7. **MCP 审批**：`requires_approval` 由 `MCPToolAdapter` 显式配置（默认 False），Gateway 不强制；计划字段仍是唯一开关。

## 5. 功能点检测矩阵

| 需求 | 状态 | 证据 |
|---|---|---|
| 长任务 / 中断恢复 | 通过 | 30 分钟 6 步、kill -9 后 completed、1815s/1934s 报告；真实 Restate |
| 工具治理（MCP/Skills） | 通过 | 16 个官方 MCP 工具真实发现与调用；技能包注入规划 |
| 长期记忆 | 通过 | 事实 + 情节、org/user 隔离、跨用户不泄漏测试 |
| 用户权限隔离 | 通过（单机） | token→角色→工具白名单；审批需 operator；MCP 工具受白名单 |
| 审计 / 哈希链 | 通过 | 写入期不变量、篡改/截断检测、`agent-runtime verify` |
| Benchmark 量化 | 通过 | 30 任务、两变体、8 指标、报告脚本 |
| 真实模型 | 部分 | 配置/客户端/`llm-check` 就绪，本机无密钥未跑真实模型 |
| 多 worker / 多副本 | 不在范围 | 边界信封为单实例 |

# 09 · 分轮开发计划（R1–R10）

> 本文把 `docs/04-mvp-plan.md` 的 M0–M9 工作包拆成**可独立验收、可回滚**的开发轮次。
> 每一轮的固定流程：**实现 → 跑测试与 ruff → 独立审查 → 修复 → git 提交**。
> 所有文档、注释、提交信息使用中文；代码标识符保持英文。
>
> 基线：2026-12-10 已完成 14 个契约测试（提交 `87e8a12`），此后按 R1–R11 完成全部实现。
> 停止条件：完成全部 R1–R10，或到达用户约定的 8:30。

## 总览

| 轮次 | 子需求 | 对应工作包 | 主要文件 | 验收标准 |
|---|---|---|---|---|
| R1 | 持久化账本与数据库基座 | M0、M3（存储部分） | `audit/db.py`、`audit/ledger.py`、`audit/side_effects.py` | SQLite 账本通过全部契约测试；并发追加不交叉；链校验能定位断点；`cli verify` 可查 |
| R2 | 工具网关、内置工具、权限 | M2（内置部分）、M5 | `tools/gateway.py`、`tools/builtin.py`、`permissions.py` | 工具只经网关；越权/未知工具被拒并留痕；副作用按幂等键恰好一次；三角色测试通过 |
| R3 | 本地 durable 内核与审批闸门 | M3、M4 | `runtime/journal.py`、`runtime/context.py`、`runtime/steps.py`、`runtime/gates.py`、`runtime/workflows.py` | 重放不重执行；崩溃后按 intent/result 对账；审批挂起零算力、超时自动拒绝；恢复后继续 |
| R4 | MCP 适配 | M2（MCP 部分） | `tools/mcp.py`、`tests/fixtures/fake_mcp_server.py` | 真实 stdio 子进程发现工具；名称前缀防冲突；调用经网关与白名单 |
| R5 | 真 Planner | M1 | `llm.py`、`runtime/planner.py` | 结构化 JSON 计划；非法计划拒绝并重试一次；`plan.revised` 只能改未执行步骤；模型/harness 元数据入账 |
| R6 | 长期记忆 | M6 | `memory/store.py` | 事实按 org/user 分区；可溯源到 run_id+seq；摘要可写读；用户 A 的检索不到 B 的 |
| R7 | 评测 | M7 | `eval/runner.py`、`eval/scorers.py`、`eval/tasks/*.jsonl` | 20–30 任务；三类打分器；同任务集跑 ≥2 harness；输出 JSON + Markdown 对比表；重复副作用硬门槛 |
| R8 | 可观测与命令面 | M8 | `observability.py`、`cli.py` | 每个 run 可查事件时间线；失败定位到步；submit/status/timeline/approve/resume/verify 可用 |
| R9 | 硬化：崩溃、长任务、压测 | M9 | `scripts/crash-drill.ps1`、`scripts/long-run.ps1`、慢速测试 | 真实 `kill -9` 后副作用仍只有一次；30 分钟任务可跑完；批量压测吞吐达标 |
| R10 | 文档、验收与 Restate 说明 | M0、M9 | `README.md`、`HANDOFF.md`、`docs/reports/*` | 六条需求逐条有证据；文档索引与状态更新；Restate 适配状态如实记录 |

## 关键接口（先定契约，后填实现）

### 账本与存储

```python
class Database:                       # audit/db.py
    def __init__(self, url: str) -> None
    def tx(self): ...                 # BEGIN IMMEDIATE 上下文
    def close(self) -> None

class SqliteLedger(Ledger):           # audit/ledger.py
    def __init__(self, db: Database) -> None

class SideEffectStore:                # audit/side_effects.py
    def get(self, key: str) -> SideEffect | None
    def put(self, key: str, *, channel: str, result: Any, external_id: str | None) -> bool
```

**约定**：`payload` 一律存 canonical JSON；查询字段用 `json_extract`，不假设列存在；
`append` 在单事务内读上一条 `seq/digest` 并写入，禁止在事务外分配 seq。

### 工具网关

```python
ToolFn = Callable[[Mapping[str, Any], str], Awaitable[Any]]   # (args, idempotency_key)

class ToolSpec:
    name: str
    required: tuple[str, ...]
    side_effect: bool
    fn: ToolFn | None

class Gateway:
    async def invoke(self, name, args, *, idempotency_key) -> Any
```

**约定**：网关是唯一副作用出口；`ensure_allowed` 用当前身份算出的 `allowed`；
副作用先查 `SideEffectStore`，命中返回上次结果并带 `deduped=True`；
失败异常必须携带 `idempotency_key`。

### 本地 durable 内核

```python
class Journal:                        # audit/durable.py
    def get_row(self, run_id: str, step_key: str) -> tuple[bool, Any]
    def put(self, run_id: str, step_key: str, value: Any) -> bool   # 先写者优先

class LocalDurableContext:
    run_id: str
    async def run(self, name: str, fn: Callable[..., Any], *args, **kwargs) -> Any
    async def promise(self, name: str, timeout_s: float | None = None) -> Any
```

**约定**：`ctx.run` 的 name 在同一次 run 内必须唯一（Restate 重放同样依赖这一点）；
重放命中直接返回、**不执行 fn**；`promise` 未决时抛 `Suspended`（挂起不占算力），
超时抛 `TimeoutError` 由调用方解释成"默认拒绝"；审计 append 必须发生在 `ctx.run` 里（双写陷阱）。

### 权限

```python
class Role(StrEnum): ADMIN, OPERATOR, VIEWER
class User: id, org_id, role, display_name          # 不含 token
class UserRegistry:
    def add_user(self, user, *, extra_tools=(), denied_tools=()) -> str  # 返回明文 token（仅此一次）
    def authenticate(self, token: str) -> User | None
    def allowed_tools(self, user: User, *, available=None) -> frozenset[str]
    def can_approve(self, user: User) -> bool
```

**约定**：没有"查全部用户"的接口；表里只存 `sha256(token)`；跨 org 一律 `PermissionError`，
由调用方落审计。审批权限是"角色 ≥ operator 且同 org"，在写信号前校验。

## 每轮审查清单

1. 新增/修改函数是否都有中文 docstring，且说明"为什么"而不只是"做什么"。
2. 是否新增了没有测试覆盖的分支（尤其失败与越权分支）。
3. 是否违反 `docs/03` 的四条红线（双写、闭包捕获可变状态、审计只在 durable 回调写）。
4. 是否引入第三方依赖（本项目坚持标准库优先；确需依赖必须写进 `pyproject.toml` 并说明）。
5. `pytest` 全绿、`ruff check src tests` 无告警；CLI 冒烟命令可跑。
6. 文档中的状态（规划/已实现）与实际一致，不夸大。

## 风险与降级

| 风险 | 处置 |
|---|---|
| Restate Windows 无二进制、WSL 下载失败 | R3 的本地 durable 内核保证语义可验收；Restate 适配层保持隔离（`runtime/restate_app.py`），在 R10 如实记录烟雾测试结果 |
| Python 3.14 与第三方 SDK 不兼容 | 全部核心逻辑仅用标准库；SDK 作为可选依赖 |
| 时间不足 | 按 `docs/04` 的砍范围顺序：先砍 M8 花哨部分，再砍摘要，再砍 M5 到两角色；**不砍 M3/M7** |

## 进度记录

| 轮次 | 范围 | 状态 | 证据 |
|---|---|---|---|
| R1 | SQLite 存储基座 + 哈希链账本 | 已完成并提交（9764905） | `tests/test_storage.py`（8 项：并发 seq、篡改检测、终态拒绝、副作用表） |
| R2 | 工具网关 + 内置工具 + MCP + 权限 | 已完成并提交（fdc71db） | `tests/test_tools.py`（17 项）、`tests/test_mcp.py`（14 项） |
| R3 | 本地 durable 内核 + 编排 + 审批 | 已完成并提交（5fffeec） | `tests/test_runtime.py`（10 项，含崩溃重放不重复发信） |
| R5 | LLM Planner（JSON 解析、单次重试、revise） | 已完成并提交（beaca68） | `tests/test_planner_llm.py`（25 项，全部假 llm） |
| R6 | 长期记忆（事实 + 情节，用户隔离） | 已完成并提交（cf9d717） | `tests/test_memory.py`（10 项） |
| R7 | 评测执行器与打分器 | 已完成并提交（79ff1a5） | `tests/test_eval.py`（14 项） |
| R4 | Restate 适配层 | 已完成并提交（476a1d8）；**2026-12-10/11 已连真实 Restate 1.8.1 跑通 5 步 + kill -9 + 审批通过/拒绝 + 30 分钟长任务（1815s）+ 长任务中途崩溃恢复（1934s）** | `tests/test_restate_adapter.py`（17 项）＋ `docs/reports/restate-e2e.log.md`、`restate-long-30min.log`、`restate-long-crash.log` |
| R8 | CLI（run/approve/inspect/verify/bench）与可观测 | 已完成并提交（995cc4d） | `tests/test_cli.py`（10 项）、`tests/test_local_adapter.py`（7 项） |
| R9 | 技能包、长任务、并发与 30 分钟 soak | 已完成并提交（2078325） | `tests/test_skills.py`（26 项）、`tests/test_concurrency.py`（2 项）、soak/长跑报告 |
| R7+ | 可替换 harness 对比矩阵 | 已完成并提交（bb80b3f） | `scripts/bench_matrix.py`、`docs/benchmark-report.md` |
| R10 | 文档、验收报告、Restate 说明 | 已完成（本文档、README、HANDOFF、docs/11） | — |
| R11 | 真实模型接入（配置模板 + 标准库客户端 + `llm-check`） | 已完成并提交 | `config/llm.example.toml`、`src/agent_runtime/llm.py`、`tests/test_llm.py`（7 项） |
| R12 | MCP Server（stdio，七个工具）与 DSH 接入 | 已完成 | `src/agent_runtime/mcp_server.py`、`tests/test_mcp_server.py`（5 项）、`docs/14-mcp-server.md` |
| R13 | P1：真实模型、取消、原子配额、用量成本、resources/prompts | 已完成（2026-12-11） | `tests/test_mcp_server.py`（20 项）、`tests/test_envelope.py`、`docs/16-p1-delivery.md` |

当前全量：248 个测试通过，`ruff check src tests scripts` 全绿（2026-12-11，含 P1 用例）。
Restate 已补真实端到端、kill -9、审批、30 分钟长跑与长任务中途崩溃；真实模型只剩
“填入密钥后跑一次 `llm-check`/`plan --llm-config`”这一步，多 worker 仍明确不在范围，
见 `docs/11-acceptance.md` 末表。

## 审查轮（2026-12-11）

对全量代码做了一次分组审查（审计/运行时/工具/外围），修复了 SSRF、MCP 环境泄漏、SMTP 头注入、
账本写入期不变量、审批信号丢失、同 run 并发、评测口径等缺陷，新增 `tests/test_hardening.py`。
报告与残余风险见 [13-code-review.md](13-code-review.md)。

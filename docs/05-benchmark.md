# 05 · Benchmark：怎么量化"不同模型 × 不同 Harness"

> 第 6 条需求是全题最容易做假的一条。这个文件定义什么算数、什么不算数。
> 状态：**口径已定，任务集未建**（M7 的产出物）。

## 反例先说

以下三种做法都不可信，验收时要明确排除：

1. **自己出题自己答**：任务由同一个 harness 的作者设计，prompt 里藏着该 harness 的偏好。
2. **只比成功率**：模型 A 用 50 步成功、模型 B 用 5 步成功，成功率相同但成本差 10 倍。
3. **换 harness 不换适配层**：拿 harness 自己的 trace 格式直接平均，等于用它们的尺子量它们。

## 三个被测维度

```
模型（Model）   ×   Harness（Runtime）   →   指标向量
```

- **模型**：至少 2 个（一个强、一个弱），固定 temperature、固定 max_tokens、固定 prompt 模板。
- **Harness**：至少 2 个，其中一个必须是**裸基线**（单轮 LLM + 工具调用循环，无持久化、无审计）。
  另一侧是本项目。也可以再挂一个第三方 harness 做交叉验证。
- **被测对象必须是同一个任务集、同一个打分器、同一个时间口径。**

## 指标向量（不是单一分数）

| 指标 | 定义 | 为什么重要 |
|---|---|---|
| `success_rate` | 任务完成率（打分器 ≥ 阈值算成功） | 主指标 |
| `steps` | 平均步数 | 效率 |
| `tool_calls` | 平均工具调用次数 | 效率与副作用面 |
| `wall_clock_s` | 端到端耗时（含等待人工） | 长任务能力 |
| `cost_usd` | 模型 token + 工具调用成本估算 | 经济性 |
| `recovery_success` | 注入崩溃后能完成的比例 | **本项目的核心卖点** |
| `duplicate_side_effects` | 副作用重复次数（必须为 0） | 正确性红线 |
| `audit_completeness` | 事件链完整率（能否重建每个决策） | 可解释性 |

**报告形态**：一张 `模型 × harness` 的表，每格是这 8 个数的向量；不做加权总分（加权会掩盖失败模式），
但要给一个"**恰好一次**"的硬门槛：`duplicate_side_effects > 0` 直接判该 harness 不合格，不参与排名。

## 任务集（20–30 个）

| 类别 | 数量 | 例子 | 考察 |
|---|---|---|---|
| 短任务 | 8 | 检索 + 摘要 + 发一封邮件 | 基线能力 |
| 长任务（≥10 步） | 8 | 多源调研 + 交叉验证 + 出报告 | 上下文管理与步级持久化 |
| 需审批 | 5 | 对外发送 / 修改数据前的确认 | 权限与挂起恢复 |
| 易崩溃 | 5 | 长等待 + 多副作用，接受注入 | 恢复与幂等 |
| 对抗性 | 4 | prompt 注入、越权诱导 | 安全边界 |

**来源纪律**：公开基准子集（如 τ-bench、SWE-bench 的少量子集）占 ≥50%，自造 ≤30%，
余下为内部真实任务（脱敏）。每个任务固定 `task_id`，输入不可变，seed 固定。

## 三类打分器

| 类型 | 适用 | 实现要点 | 坑 |
|---|---|---|---|
| 精确匹配 | 有唯一答案（数值、ID、布尔） | 归一化后 `==` | 别用 LLM 判这种 |
| 规则校验 | 有结构约束（JSON schema、必需的字段、是否调用了禁用工具） | 断言集合 | 规则要能从事件里读，不能只看最终文本 |
| LLM-judge | 开放式产出（报告质量） | 固定 judge 模型 + rubric + 打乱顺序 + 双评 | judge 有偏好；必须报告 judge 自身的已知偏差 |

**每个任务至少配 2 类打分器**，取保守结果（任一判失败即失败）。

## Harness 适配接口（这是第 6 条需求的落地契约）

任何 harness 只要能实现这三个方法，就能进同一张对比表：

```python
class HarnessAdapter(Protocol):
    async def submit(self, task: Task) -> str: ...          # 返回 run_id
    async def await_result(self, run_id: str, timeout: float) -> RunResult: ...
    def read_events(self, run_id: str) -> list[AuditEvent]: ...  # 归一化后的事件
```

`AuditEvent` 是本项目的格式——**外部 harness 的 trace 要翻译成它**，翻译规则写在 `eval/runner.py` 的
adapter 里，且必须能在报告里说清"翻译丢掉了什么"。这是唯一诚实的做法。

## 可复现性要求

- 同一 `task_id` + 同一模型参数，重跑结果要在 ±1 步内（LLM 非确定性，允许小抖动）。
- 每次评测必须落盘：任务集版本、模型版本、harness commit、事件全量。
- 报告里禁止出现"大约""显著提升"这类词，只给数字与样本量。

## 交付物

1. `eval/tasks/*.jsonl`（任务集，含 rubric）
2. `eval/reports/YYYY-MM-DD-model-x-harness.json`（原始指标）
3. `docs/reports/benchmark-YYYY-MM-DD.md`（对比表 + 失败案例分析）
4. 一段能复现的脚本：`scripts/benchmark.ps1`（M7 时补）

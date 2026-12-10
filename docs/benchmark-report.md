# 本地 Harness 对比报告（离线基线）

- 生成时间：2026-12-10T23:03:37+08:00
- 环境：Python 3.14.7 / Windows 11（E:\workspace\full-stack\agent-runtime-v2\.venv\Scripts\python.exe）
- 口径：同一任务集、同一打分口径、固定 seed=7，并发 4；两种适配器均为本地实现。
- 限制：`local-scripted` 与 `local-approval` 是同一实现的两种 harness 变体，不是两个模型；成本为 0，恢复成功率未测量（没有崩溃恢复样本）。
- 真实模型接入方式见 docs/05-benchmark.md 与 `HarnessAdapter` 协议。

| adapter | 任务数 | 成功率 | 步数 | 工具调用 | 耗时s | 成本USD | 恢复成功率 | 重复副作用 | 审计完整率 |
|---|---|---|---|---|---|---|---|---|---|
| local-approval | 30 | 100.0% | 5.0 | 4.0 | 0.29 | 0.0000 | — | 0 | 100.0% |
| local-scripted | 30 | 100.0% | 5.0 | 4.0 | 0.24 | 0.0000 | — | 0 | 100.0% |


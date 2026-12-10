# 测试

目前只有**契约测试**：守护骨架的不变量（事件链、折叠、I1–I8、计划校验、幂等键纯度），
不依赖 Restate / 网络 / 模型。

```powershell
cd E:\workspace\full-stack\agent-runtime-v2
pwsh scripts/dev.ps1            # 建 venv + 装 pytest + 跑测试
# 或
.\.venv\Scripts\python.exe -m pytest -q
```

| 文件 | 守护什么 |
|---|---|
| `test_contracts.py` | 哈希链可校验且能发现篡改、seq 连续、折叠语义、I4/I5/I6/I7/I8 真的会拦人、计划校验挡住 `$from` 坑、`call_key` 是纯函数 |

后续（跟 HANDOFF.md 的 S 编号对齐）：

- `test_crash.py`（S3）：杀进程后工具调用次数 = 1、`side_effects` 行数 = 1、审计无重复 result；
- `test_approval.py`（S4）：挂起 → 放行 → 继续；超时 → 自动拒绝且落审计；
- `test_tenancy.py`（M5）：A 的组织数据在 B 的查询里不可达（含记忆与工具凭据）；
- `test_eval.py`（M7）：同一批任务在两个 mock harness 上得出可比的矩阵。

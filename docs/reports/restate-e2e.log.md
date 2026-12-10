# 真实 Restate 端到端与崩溃恢复记录（2026-12-10）

> 环境：Windows 11 + WSL2 Ubuntu，Restate Server 1.8.1（musl），
> restate-sdk-python 1.6.0，uvicorn 0.56.0，Python 3.12.3。
> 服务端与 endpoint 都在 WSL 内；部署注册使用 `use_http_11: true`。

## 1. 部署注册

```text
POST http://127.0.0.1:9070/deployments
{"uri":"http://127.0.0.1:9080","use_http_11":true}

→ 部署 id: dp_11WTR4P2bH3rmaFkrJtrhzH
  服务: AgentRun (Workflow)
  handlers: approve (Shared), run (Workflow)
  sdk_version: restate-sdk-python/1.6.0
  min_protocol_version: 5, max_protocol_version: 7
```

## 2. 正常 5 步运行（run_restate_5）

任务：「Restate durable execution 是什么」。

```text
$ scripts/restate_wsl.sh run run_restate_5 "Restate durable execution 是什么"
{"run_id": "run_restate_5", "status": "completed",
 "steps": {"s1": "done", "s2": "done", "s3": "done", "s4": "done", "s5": "done"},
 "tool_calls": 4, "event_count": 17}

$ scripts/restate_wsl.sh verify run_restate_5
链完整（共 17 条事件）
```

事件序列（`inspect --events`）：

```text
1  run.created          restate
2  run.claimed          restate
3  plan.ready           planner
4  tool.intent          runtime   (s1 web_search)
5  tool.result          runtime
6  step.completed       runtime
7  tool.intent          runtime   (s2 fetch_page)
8  tool.result          runtime
9  step.completed       runtime
10 tool.intent          runtime   (s3 summarize)
11 tool.result          runtime
12 step.completed       runtime
13 tool.intent          runtime   (s4 send_email)
14 tool.result          runtime
15 step.completed       runtime
16 step.completed       runtime   (s5 finalize)
17 run.completed        runtime
```

## 3. kill -9 崩溃恢复（run_crash_1796918788）

```text
$ scripts/restate_crash.sh
run_id=run_crash_1796918788
kill -9 endpoint ...
restart endpoint ...
endpoint 已恢复，等待 Restate 重放 ...

{"run_id": "run_crash_1796918788", "status": "completed",
 "steps": {"s1": "done", "s2": "done", "s3": "done", "s4": "done", "s5": "done"},
 "tool_calls": 4, "event_count": 17}

链完整（共 17 条事件）
outbox_before=1 outbox_after=1 新增=0
```

endpoint 在调用中途被 `kill -9`，由 Restate 重放后完成；审计中只有一条 s4
`tool.result`，无 `step.failed`/`run.failed`。

## 4. 审批路径（ARV2_RESTATE_APPROVAL=1）

### 4.1 通过（run_approval_2）

任务：「Python 官方教程 入门」。

```text
== 审批前 ==
status=waiting_approval event_count=14 pending_approval=s4
s4 status=awaiting_approval requires_approval=true

$ POST /AgentRun/run_approval_2/approve
{"step_id":"s4","decision":"approved","signal":"approve:s4"}

== run 响应 ==
{"run_id":"run_approval_2","status":"completed",
 "steps":{"s1":"done","s2":"done","s3":"done","s4":"done","s5":"done"},
 "tool_calls":4,"event_count":19}
链完整（共 19 条事件）
approvals.s4 = approved by alice（note: 真实 Restate 审批演练）
```

### 4.2 拒绝（run_approval_3）

```text
$ POST /AgentRun/run_approval_3/approve
{"step_id":"s4","decision":"rejected","signal":"approve:s4"}

结果：status=cancelled，s4=failed（未执行 send_email），16 条事件，链完整。
```

第一次尝试 `run_approval_1` 因 s2 `fetch_page` 对 restate.dev 返回 403 而在
审批前失败，说明“工具失败 → run.failed”也按预期落账；换用可抓取的
docs.python.org 后通过。

## 5. 结论与注意

- endpoint 被 kill 后由 Restate 重放并完成，审计链完整、无失败事件。
- workflow 挂起在审批 promise 上，shared handler `approve` 解析后 run 继续，
  审计里 `approval.requested`/`approval.resolved` 各一条。
- 该崩溃任务与 `run_restate_5` 抓到同一页面、摘要相同，`send_email` 的确定性
  `external_id` 相同（`mail_0451cac57beaffa27a91`），outbox 文件被内容覆盖，
  所以“文件数不变”不能单独作为“没有重复发送”的证据；判断依据是事件流中只有
  一条 `tool.result`（s4）且 `deduped` 字段与文件内容一致。
- 更窄的“外部副作用已发生、journal 尚未记录”窗口由本地子进程测试
  `test_real_process_crash_does_not_duplicate_email` 覆盖。

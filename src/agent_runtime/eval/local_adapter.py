"""把 ``LocalRuntime`` 适配成 ``HarnessAdapter``，让评测矩阵可以离线跑本地实现。

设计要点：

* 每次 ``run`` 使用独立临时 sqlite 与独立临时目录，结束后关闭并清理——评测之间
  没有状态泄漏，失败也不会污染下一次运行；
* 工具通过构造参数注入。默认用内置工具（``web_search`` 会联网），评测/测试请传入
  :func:`offline_tool_specs` 的离线工具，保证不访问网络、不真发邮件；
* 默认不测量崩溃恢复：``recovery_success`` 置为 ``None``（报告显示"未测量"），
  需要恢复指标时由专门的崩溃演练任务集提供。
"""

from __future__ import annotations

import hashlib
import json
import logging
import shutil
import tempfile
import time
from collections import Counter
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..audit.db import Database
from ..audit.side_effects import SideEffectStore
from ..config import Config
from ..domain.events import EventType
from ..domain.state import STATUS_WAITING_APPROVAL
from ..runtime.local import LocalRuntime, RuntimeOptions
from ..runtime.planner import ScriptedPlanner
from ..tools.builtin import BUILTIN_TOOLS
from ..tools.builtin import summarize as builtin_summarize
from ..tools.gateway import Gateway, ToolSpec
from ..tools.permissions import Role, User
from .runner import HarnessAdapter, RunResult, Task

logger = logging.getLogger(__name__)

OFFLINE_PAGE_TEXT = "这是离线抓取的正文。内容固定，用于评测，不访问网络。"



def _duplicate_tool_results(events: list[Any]) -> int:
    """统计同一 call_key 落了多条 tool.result 的次数。

    写入期校验已经会拒绝重复结果；这里保留统计，是为了评测报告能证明
    "审计链里没有出现重复"，而不是靠适配器硬编码 0。
    """
    counts = Counter(
        str(event.payload.get("call_key") or "")
        for event in events
        if event.type == EventType.TOOL_RESULT
    )
    return sum(count - 1 for count in counts.values() if count > 1)


class LocalHarnessAdapter(HarnessAdapter):
    """在临时数据库上执行一次本地运行，并把结果映射成 ``RunResult``。"""

    name = "local"

    def __init__(
        self,
        *,
        planner: Any | None = None,
        tools: Mapping[str, ToolSpec] | None = None,
        user_id: str = "eval_user",
        org_id: str = "default",
        tool_timeout_s: float = 30.0,
        name: str | None = None,
        auto_approve: bool = False,
    ) -> None:
        self.planner = planner or ScriptedPlanner()
        self.tools = dict(tools) if tools is not None else dict(BUILTIN_TOOLS)
        self.user_id = user_id
        self.org_id = org_id
        self.tool_timeout_s = tool_timeout_s
        #: 允许同一份实现以不同名字进入对比矩阵（如"需审批"与"免审批"两种 harness）。
        self.name = name or type(self).name
        #: 评测专用：遇到审批请求时自动以 operator 身份批准，用于量化审批路径开销。
        self.auto_approve = auto_approve

    async def run(self, task: Task) -> RunResult:
        started = time.perf_counter()
        tmpdir = tempfile.mkdtemp(prefix="agent-runtime-eval-")
        runtime: LocalRuntime | None = None
        try:
            db_url = f"sqlite:///{Path(tmpdir) / 'audit.db'}"
            config = Config(database_url=db_url)
            db = Database(db_url)
            store = SideEffectStore(db)
            gateway = Gateway(
                self.tools,
                allowed=frozenset(self.tools),
                user_id=self.user_id,
                org_id=self.org_id,
                side_effects=store,
                timeout_s=self.tool_timeout_s,
            )
            runtime = LocalRuntime(
                db,
                planner=self.planner,
                gateway=gateway,
                config=config,
                options=RuntimeOptions(tool_timeout_s=self.tool_timeout_s),
                side_effects=store,
            )
            summary = await runtime.run(task.prompt, user_id=self.user_id, org_id=self.org_id)
            run_id = summary["run_id"]
            approval_hops = 0
            if self.auto_approve:
                approver = User(
                    id="eval_approver",
                    org_id=self.org_id,
                    role=Role.OPERATOR,
                    display_name="评测自动审批人",
                )
                for _ in range(20):  # 防御性上限：每次只批当前一个待审步骤
                    state = runtime.get_state(run_id)
                    if state.status != STATUS_WAITING_APPROVAL:
                        break
                    pending = state.pending_approval
                    if pending is None:
                        break
                    await runtime.approve(
                        run_id, pending, decision="approved", by=approver, note="评测自动审批"
                    )
                    approval_hops += 1
                summary = await runtime.execute(run_id)
            state = runtime.get_state(run_id)
            audit_complete = True
            try:
                runtime.verify(run_id)
            except Exception as exc:  # noqa: BLE001 - 审计不完整不应让评测崩溃
                audit_complete = False
                logger.warning("本地运行 %s 审计校验失败：%s", run_id, exc)
            output = dict(summary)
            return RunResult(
                task_id=task.task_id,
                ok=summary.get("status") == "completed",
                final_output=output,
                wall_clock_s=time.perf_counter() - started,
                # 与评测口径一致：steps 记"计划了几步"，失败时不因少执行而低估任务规模。
                steps=len(state.plan or []),
                tool_calls=state.tool_calls,
                cost_usd=0.0,
                duplicate_side_effects=_duplicate_tool_results(runtime.events(run_id)),
                audit_complete=audit_complete,
                approval_hops=approval_hops,
                recovery_success=None,
            )
        except Exception as exc:
            logger.exception("本地评测任务 %s 执行失败", task.task_id)
            return RunResult(
                task_id=task.task_id,
                ok=False,
                final_output={},
                wall_clock_s=time.perf_counter() - started,
                cost_usd=0.0,
                duplicate_side_effects=0,
                audit_complete=False,
                error=f"{type(exc).__name__}: {exc}",
                recovery_success=None,
            )
        finally:
            if runtime is not None:
                runtime.close()
            shutil.rmtree(tmpdir, ignore_errors=True)

    async def cancel(self, run_id: str) -> None:
        """每次 run 自带临时运行时，没有可取消的共享任务；只记录日志。"""
        logger.info("LocalHarnessAdapter.cancel 无操作（run=%s）", run_id)


def offline_tool_specs(outbox_dir: str | Path) -> dict[str, ToolSpec]:
    """构造离线工具集：固定搜索/抓取结果，邮件写入临时 outbox，不联网。"""
    outbox = Path(outbox_dir)

    async def web_search(query: str, limit: int = 5) -> dict[str, Any]:
        if not query.strip():
            raise ValueError("query 不能为空")
        count = max(1, min(int(limit), 5))
        return {
            "query": query,
            "items": [
                {
                    "title": f"离线结果 {index}",
                    "url": f"https://offline.invalid/{index}",
                    "snippet": f"关于「{query.strip()}」的离线摘要 {index}",
                }
                for index in range(1, count + 1)
            ],
        }

    async def fetch_page(url: str) -> dict[str, Any]:
        if not url.startswith(("http://", "https://")):
            raise ValueError("url 必须以 http:// 或 https:// 开头")
        return {"url": url, "title": "离线页面", "text": OFFLINE_PAGE_TEXT}

    async def send_email(to: str, body: str, subject: str = "Agent 结果") -> dict[str, Any]:
        if "@" not in to:
            raise ValueError(f"邮箱格式不正确：{to}")
        if not body.strip():
            raise ValueError("body 不能为空")
        outbox.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(f"{to}\x00{subject}\x00{body}".encode()).hexdigest()[:20]
        external_id = f"mail_{digest}"
        path = outbox / f"{external_id}.json"
        payload = {"to": to, "subject": subject, "body": body, "mode": "offline"}
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return {
            "external_id": external_id,
            "deduped": False,
            "mode": "offline",
            "to": to,
            "path": str(path),
        }

    specs = (
        ToolSpec("web_search", required=("query",), fn=web_search, description="离线搜索（固定结果）"),
        ToolSpec("fetch_page", required=("url",), fn=fetch_page, description="离线抓取（固定正文）"),
        ToolSpec("summarize", required=("text",), fn=builtin_summarize, description="内置抽取式摘要"),
        ToolSpec(
            "send_email",
            required=("to", "body"),
            side_effect=True,
            fn=send_email,
            description="写入临时 outbox，不联网",
        ),
    )
    return {spec.name: spec for spec in specs}

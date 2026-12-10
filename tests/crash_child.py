"""子进程崩溃演练的辅助脚本：在副作用落库之后立即``os._exit``，模拟进程被杀。

单独放一个文件，是为了让父测试用真实子进程启动它——比线程里抛异常更接近
"断电/被 kill"这种真实故障：Python 不会执行 finally，journal 停在半写状态。
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from typing import Any

from agent_runtime_v2.audit.db import Database
from agent_runtime_v2.audit.ledger import SqliteLedger
from agent_runtime_v2.audit.side_effects import SideEffectStore
from agent_runtime_v2.runtime.local import LocalRuntime, RuntimeOptions
from agent_runtime_v2.runtime.planner import ScriptedPlanner
from agent_runtime_v2.tools.gateway import Gateway, ToolSpec

CRASH_CODE = 17
CALLS_FILE = "crash_calls.txt"


def _record_calls(directory: Path, tool: str) -> None:
    """把真实执行过的工具名追加到文件：落库 + 落盘，崩溃后仍可核对次数。"""
    with (directory / CALLS_FILE).open("a", encoding="utf-8") as handle:
        handle.write(tool + "\n")


def build_gateway(db: Database, directory: Path) -> Gateway:
    async def web_search(query: str) -> dict[str, Any]:
        _record_calls(directory, "web_search")
        return {"query": query, "items": [{"title": "T", "url": "https://example.com/a"}]}

    async def fetch_page(url: str) -> dict[str, Any]:
        _record_calls(directory, "fetch_page")
        return {"url": url, "title": "T", "text": "正文。"}

    async def summarize(text: str) -> dict[str, Any]:
        _record_calls(directory, "summarize")
        return {"summary": "摘要"}

    async def send_email(to: str, body: str, subject: str = "S") -> dict[str, Any]:
        _record_calls(directory, "send_email")
        return {"external_id": "mail_fixed", "deduped": False, "mode": "outbox", "to": to}

    specs = {
        "web_search": ToolSpec("web_search", required=("query",), fn=web_search),
        "fetch_page": ToolSpec("fetch_page", required=("url",), fn=fetch_page),
        "summarize": ToolSpec("summarize", required=("text",), fn=summarize),
        "send_email": ToolSpec(
            "send_email", required=("to", "body"), side_effect=True, fn=send_email
        ),
    }
    class CrashGateway(Gateway):
        async def invoke(self, name: str, args: dict[str, Any], *, idempotency_key: str) -> Any:
            result = await super().invoke(name, args, idempotency_key=idempotency_key)
            if name == "send_email":
                # 副作用已由网关写入 side_effects 表；此刻硬退出，journal 来不及记 call。
                os._exit(CRASH_CODE)
            return result

    return CrashGateway(
        specs,
        allowed=frozenset(specs),
        side_effects=SideEffectStore(db),
        timeout_s=5.0,
    )


def main() -> int:
    if len(sys.argv) < 4:
        print("用法：crash_child.py <db_url> <run_id> <workdir>", file=sys.stderr)
        return 2
    db_url, run_id, workdir = sys.argv[1], sys.argv[2], Path(sys.argv[3])
    db = Database(db_url)
    runtime = LocalRuntime(
        db,
        ledger=SqliteLedger(db),
        planner=ScriptedPlanner(),
        gateway=build_gateway(db, workdir),
        options=RuntimeOptions(tool_timeout_s=5.0),
    )
    asyncio.run(runtime.execute(run_id))
    return 0


if __name__ == "__main__":
    sys.exit(main())

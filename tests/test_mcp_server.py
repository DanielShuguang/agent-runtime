"""MCP server 的协议级测试：用子进程按 JSONL 收发，验证真实 stdio 行为。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


def _call(db: Path, messages: list[dict]) -> list[dict]:
    """启动一次 server，发送消息，读到 EOF 后解析所有响应。"""
    env = dict(os.environ)
    env.update(
        {
            "ARV_MCP_FAKE_TOOLS": "1",
            "ARV_MCP_DB": str(db),
            "PYTHONPATH": str(REPO_ROOT / "src"),
        }
    )
    payload = "\n".join(json.dumps(m, ensure_ascii=False) for m in messages) + "\n"
    completed = subprocess.run(
        [sys.executable, "-X", "utf8", "-m", "agent_runtime.mcp_server", "--db", str(db)],
        input=payload,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        cwd=REPO_ROOT,
        timeout=120,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    replies = []
    for line in completed.stdout.splitlines():
        if line.strip():
            replies.append(json.loads(line))
    return replies


def _tool_text(reply: dict) -> dict:
    assert reply["result"]["isError"] is False, reply
    return json.loads(reply["result"]["content"][0]["text"])


def test_initialize_and_tools_list(tmp_path: Path) -> None:
    replies = _call(
        tmp_path / "mcp.db",
        [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        ],
    )
    assert replies[0]["result"]["serverInfo"]["name"] == "agent-runtime"
    names = {tool["name"] for tool in replies[1]["result"]["tools"]}
    assert {"runtime_run", "runtime_submit", "runtime_execute", "runtime_inspect"} <= names
    assert {"runtime_approve", "runtime_verify", "runtime_events"} <= names


def test_run_and_verify_roundtrip(tmp_path: Path) -> None:
    db = tmp_path / "mcp.db"
    replies = _call(
        db,
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "runtime_run",
                    "arguments": {"task": "MCP 测试", "user_id": "alice", "org_id": "default"},
                },
            }
        ],
    )
    summary = _tool_text(replies[0])
    assert summary["status"] == "completed"
    assert summary["tool_calls"] == 4
    assert summary["event_count"] == 17

    replies = _call(
        db,
        [
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "runtime_verify", "arguments": {"run_id": summary["run_id"]}},
            }
        ],
    )
    verified = _tool_text(replies[0])
    assert verified == {"run_id": summary["run_id"], "ok": True, "event_count": 17}


def test_approval_flow_over_two_connections(tmp_path: Path) -> None:
    db = tmp_path / "mcp.db"
    replies = _call(
        db,
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "runtime_run",
                    "arguments": {
                        "task": "MCP 审批测试",
                        "user_id": "alice",
                        "org_id": "default",
                        "approval": True,
                    },
                },
            }
        ],
    )
    waiting = _tool_text(replies[0])
    assert waiting["status"] == "waiting_approval"

    # 第二个连接继续审批：真实场景里客户端会重启 server，状态必须还在。
    replies = _call(
        db,
        [
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "runtime_approve",
                    "arguments": {
                        "run_id": waiting["run_id"],
                        "step_id": "s4",
                        "decision": "approved",
                        "note": "测试审批",
                    },
                },
            }
        ],
    )
    done = _tool_text(replies[0])
    assert done["status"] == "completed"
    assert done["event_count"] == 19


def test_invalid_decision_returns_tool_error(tmp_path: Path) -> None:
    replies = _call(
        tmp_path / "mcp.db",
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "runtime_approve",
                    "arguments": {"run_id": "missing", "step_id": "s4", "decision": "maybe"},
                },
            }
        ],
    )
    assert replies[0]["result"]["isError"] is True


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("runtime_inspect", {"run_id": "missing"}),
        ("runtime_verify", {"run_id": "missing"}),
        ("runtime_events", {"run_id": "missing"}),
        ("runtime_execute", {"run_id": "missing"}),
    ],
)
def test_unknown_run_returns_tool_error(tmp_path: Path, tool: str, arguments: dict) -> None:
    """未知 run 必须报错，而不是返回伪造的空状态或“校验通过”。"""
    replies = _call(
        tmp_path / "mcp.db",
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": tool, "arguments": arguments},
            }
        ],
    )
    result = replies[0]["result"]
    assert result["isError"] is True
    assert "run 不存在" in result["content"][0]["text"]


@pytest.mark.parametrize("limit", [0, 201, "abc"])
def test_events_limit_is_validated(tmp_path: Path, limit: object) -> None:
    replies = _call(
        tmp_path / "mcp.db",
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "runtime_submit",
                    "arguments": {"task": "limit 校验", "run_id": "limit-run"},
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "runtime_events",
                    "arguments": {"run_id": "limit-run", "limit": limit},
                },
            },
        ],
    )
    assert replies[1]["result"]["isError"] is True


def test_approve_non_waiting_run_returns_clean_message(tmp_path: Path) -> None:
    """领域错误只回中文原因，不把 ValueError: 前缀暴露给模型。"""
    replies = _call(
        tmp_path / "mcp.db",
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "runtime_submit",
                    "arguments": {"task": "未开始的任务", "run_id": "queued-run"},
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "runtime_approve",
                    "arguments": {
                        "run_id": "queued-run",
                        "step_id": "s4",
                        "decision": "approved",
                    },
                },
            },
        ],
    )
    result = replies[1]["result"]
    assert result["isError"] is True
    text = result["content"][0]["text"]
    assert "没有待审批" in text
    assert "ValueError" not in text


def test_duplicate_run_id_is_rejected(tmp_path: Path) -> None:
    """显式 run_id 重复时必须报错，不能静默把第二次任务丢掉。"""
    replies = _call(
        tmp_path / "mcp.db",
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "runtime_submit",
                    "arguments": {"task": "第一次", "run_id": "same-run"},
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "runtime_submit",
                    "arguments": {"task": "第二次", "run_id": "same-run"},
                },
            },
        ],
    )
    result = replies[1]["result"]
    assert result["isError"] is True
    assert "已存在" in result["content"][0]["text"]


@pytest.mark.parametrize("method", ["unknown/method"])
def test_unknown_method_returns_jsonrpc_error(tmp_path: Path, method: str) -> None:
    replies = _call(
        tmp_path / "mcp.db",
        [{"jsonrpc": "2.0", "id": 9, "method": method}],
    )
    assert replies[0]["error"]["code"] == -32601

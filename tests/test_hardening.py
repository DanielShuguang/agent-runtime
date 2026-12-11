"""审查后加固项的回归测试。

这些用例都对应一次真实修复，不是"为了覆盖率"补的装饰：
要么复现过故障，要么修的是一个可以被外部输入触发的安全/一致性问题。
"""

from __future__ import annotations

import asyncio
import io
import time
from email.message import EmailMessage
from typing import Self
from urllib.error import HTTPError

import pytest

from agent_runtime_v2.audit.db import Database
from agent_runtime_v2.audit.durable import LocalDurableContext
from agent_runtime_v2.audit.ledger import InMemoryLedger, SqliteLedger
from agent_runtime_v2.domain.events import EventType, InvariantError
from agent_runtime_v2.domain.state import STATUS_COMPLETED
from agent_runtime_v2.llm import LLMCallError, LLMConfig, OpenAICompatibleClient, load_llm_config
from agent_runtime_v2.runtime.local import LocalRuntime
from agent_runtime_v2.runtime.planner import Plan, Step, validate_plan
from agent_runtime_v2.tools import builtin
from agent_runtime_v2.tools.gateway import Gateway, ToolSpec
from agent_runtime_v2.tools.permissions import Role, User, UserRegistry


def _insert_run(cur, run_id: str) -> None:
    cur.execute(
        "INSERT INTO runs (run_id,org_id,user_id,task,created_at) VALUES (?,?,?,?,?)",
        (run_id, "o", "u", "t", "now"),
    )


# ---- 账本 / durable ----------------------------------------------------------


def test_nested_tx_uses_savepoint_and_keeps_outer_work(tmp_path) -> None:
    """嵌套 tx 不能报 "cannot start a transaction within a transaction"。"""
    db = Database(f"sqlite:///{tmp_path / 'nested.db'}")
    try:
        with db.tx() as cur:
            _insert_run(cur, "r1")
            with pytest.raises(RuntimeError, match="内层失败"), db.tx() as inner:
                _insert_run(inner, "r2")
                raise RuntimeError("内层失败")
            _insert_run(cur, "r3")
        rows = db.query("SELECT run_id FROM runs ORDER BY run_id")
        assert [row["run_id"] for row in rows] == ["r1", "r3"]
    finally:
        db.close()


def test_consumed_signal_payload_survives_context_restart(tmp_path) -> None:
    """信号一旦被消费，payload 必须进 journal，重放/重启还能拿到。

    否则"用户已批准、进程在写 approval.resolved 前崩溃"会被当成超时拒绝。
    """
    db = Database(f"sqlite:///{tmp_path / 'signal.db'}")
    ledger = SqliteLedger(db)
    ledger.append("r1", EventType.RUN_CREATED, {"task": "t", "user_id": "u", "org_id": "o"})
    with db.tx() as cur:
        cur.execute(
            "INSERT INTO signals (run_id,name,payload,created_at) VALUES (?,?,?,?)",
            ("r1", "approve:s4", '{"decision": "approved", "by": "alice"}', time.time()),
        )

    first = LocalDurableContext(db, "r1", ledger)
    payload = asyncio.run(first.promise("approve:s4", 60))
    assert payload == {"decision": "approved", "by": "alice"}

    # 新上下文模拟进程重启：信号已 consumed_at，但 journal 里还有 payload。
    second = LocalDurableContext(db, "r1", ledger)
    assert asyncio.run(second.promise("approve:s4", 60)) == payload
    db.close()


def test_write_time_invariant_check_rejects_bad_event() -> None:
    """写入期就拒绝非法事件，而不是留给读取时永久炸库。"""
    ledger = InMemoryLedger()
    ledger.append("r1", EventType.RUN_CREATED, {"task": "t", "user_id": "u", "org_id": "o"})
    with pytest.raises(InvariantError, match="I4"):
        ledger.append("r1", EventType.TOOL_RESULT, {"step_id": "s1", "call_key": "c", "result": {}})
    assert len(ledger.read("r1")) == 1


# ---- 运行时 ------------------------------------------------------------------


class _FalsyPlanner:
    """第一步返回空 dict，第二步通过 $from 引用它。"""

    def plan(self, task: str, **_: object) -> Plan:
        return Plan(
            steps=[
                Step("s1", tool="empty"),
                Step("s2", tool="echo", args={"v": {"$from": "s1"}}),
                Step("s3", kind="finalize"),
            ],
            model="falsy",
        )


def test_from_reference_to_empty_result_is_not_reported_missing() -> None:
    async def empty() -> dict[str, object]:
        return {}

    async def echo(v: object) -> dict[str, object]:
        return {"v": v}

    db = Database("sqlite:///:memory:")
    gateway = Gateway(
        {
            "empty": ToolSpec("empty", fn=empty),
            "echo": ToolSpec("echo", required=("v",), fn=echo),
        },
        allowed=frozenset({"empty", "echo"}),
    )
    runtime = LocalRuntime(db, planner=_FalsyPlanner(), gateway=gateway)
    try:
        summary = asyncio.run(runtime.run("引用空结果", user_id="u1", org_id="o1"))
        assert summary["status"] == STATUS_COMPLETED, summary
        events = runtime.events(summary["run_id"])
        assert not [e for e in events if e.type == EventType.STEP_FAILED]
    finally:
        runtime.close()


# ---- 工具安全 ----------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8080/x",
        "http://[::1]/x",
        "http://169.254.169.254/latest/meta-data",
        "http://localhost:9000/x",
    ],
)
def test_fetch_page_blocks_internal_targets(url: str) -> None:
    with pytest.raises(ValueError, match="内网|本机"):
        asyncio.run(builtin.fetch_page(url))


def test_send_email_rejects_header_injection() -> None:
    with pytest.raises(ValueError, match="换行"):
        asyncio.run(builtin.send_email("a@b.com", "正文", subject="ok\r\nBcc: evil@x.com"))


def test_send_email_smtp_encodes_chinese_subject(monkeypatch: pytest.MonkeyPatch) -> None:
    """手工拼 Subject 会让中文主题在 sendmail 时抛 UnicodeEncodeError。"""
    captured: dict[str, EmailMessage] = {}

    class FakeSMTP:
        def __init__(self, host: str, port: int, timeout: float) -> None:
            self.host = host

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def starttls(self) -> None:
            return None

        def login(self, user: str, password: str) -> None:
            return None

        def send_message(self, message: EmailMessage) -> None:
            captured["message"] = message

    monkeypatch.setenv("ARV2_SMTP_HOST", "smtp.example.com")
    monkeypatch.setattr(builtin.smtplib, "SMTP", FakeSMTP)
    out = asyncio.run(builtin.send_email("a@b.com", "中文正文", subject="中文主题"))
    assert out["mode"] == "smtp"
    message = captured["message"]
    assert str(message["Subject"]) == "中文主题"
    assert b"=?utf-8?" in message.as_bytes().lower()


def test_email_external_id_resists_pipe_collision() -> None:
    first = builtin._email_external_id("a@b", "x|y", "z")
    second = builtin._email_external_id("a@b|x", "y", "z")
    assert first != second


def test_mcp_subprocess_env_does_not_inherit_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_runtime_v2.tools import mcp

    monkeypatch.setenv("ARV2_SMTP_PASSWORD", "smtp-secret")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret")
    env = mcp._subprocess_env({"MCP_ALLOWED": "1"})
    assert "ARV2_SMTP_PASSWORD" not in env
    assert "OPENAI_API_KEY" not in env
    assert env["MCP_ALLOWED"] == "1"
    assert "PATH" in env


def test_duplicate_token_is_rejected() -> None:
    registry = UserRegistry()
    registry.add_user(User("alice", "org-a", Role.VIEWER, "Alice"), token="same-token-123")
    with pytest.raises(ValueError, match="令牌已被"):
        registry.add_user(User("bob", "org-b", Role.ADMIN, "Bob"), token="same-token-123")


# ---- LLM / 计划校验 ----------------------------------------------------------


def test_llm_config_repr_hides_api_key() -> None:
    config = LLMConfig(base_url="https://api.example.com/v1", api_key="sk-SECRET-123", model="m")
    assert "sk-SECRET-123" not in repr(config)


def test_llm_http_error_body_is_redacted(monkeypatch: pytest.MonkeyPatch) -> None:
    config = LLMConfig(base_url="https://api.example.com/v1", api_key="sk-SECRET-123", model="m")
    client = OpenAICompatibleClient(config)

    def boom(*args: object, **kwargs: object) -> None:
        raise HTTPError(
            "https://api.example.com/v1/chat/completions",
            401,
            "unauthorized",
            None,
            io.BytesIO(b'{"error":"invalid key sk-SECRET-123"}'),
        )

    monkeypatch.setattr("agent_runtime_v2.llm.urlopen", boom)
    with pytest.raises(LLMCallError) as excinfo:
        client.complete("hi")
    assert "sk-SECRET-123" not in str(excinfo.value)


def test_llm_config_rejects_plain_http_for_remote_host(tmp_path) -> None:
    path = tmp_path / "llm.toml"
    path.write_text(
        'base_url = "http://api.example.com/v1"\napi_key = "sk-real-key-123"\nmodel = "m"\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="https"):
        load_llm_config(path)


def test_plan_validation_rejects_forward_reference_and_bad_finalize() -> None:
    with pytest.raises(InvariantError, match="尚未出现"):
        validate_plan(
            [
                Step("s1", tool="a", args={"v": {"$from": "s2"}}),
                Step("s2", tool="b"),
            ]
        )
    with pytest.raises(InvariantError, match="finalize"):
        validate_plan(
            [
                Step("s1", tool="a"),
                Step("s2", kind="finalize"),
                Step("s3", tool="b"),
            ]
        )


# ---- CLI 数据库解析 ----------------------------------------------------------


def test_cli_db_url_prefers_env_over_default(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_runtime_v2.cli import _db_url

    monkeypatch.setenv("ARV2_DATABASE_URL", "sqlite:///env.db")
    assert _db_url(None) == "sqlite:///env.db"
    assert _db_url("explicit.db") == "sqlite:///explicit.db"

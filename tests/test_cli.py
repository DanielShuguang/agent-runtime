"""CLI 子命令测试：全部离线（monkeypatch 掉内置 HTTP），不 sleep。"""

from __future__ import annotations

import json

import pytest

from agent_runtime.cli import main
from agent_runtime.tools import builtin
from agent_runtime.tools.permissions import UserRegistry


def _fake_http_get(url: str, *, timeout: float = 15.0) -> str:
    if "duckduckgo" in url:
        return (
            "<html><body>"
            '<a class="result__a" href="https://example.com/a">示例标题</a>'
            '<a class="result__snippet">示例摘要</a>'
            "</body></html>"
        )
    return (
        "<html><head><title>示例页面</title></head>"
        "<body><p>这是离线正文，用于测试。</p></body></html>"
    )


@pytest.fixture(autouse=True)
def _isolate_llm_env(monkeypatch):
    """CLI 测试不读本地 .env，也不继承真实模型配置。"""
    monkeypatch.setattr("agent_runtime.cli.load_dotenv", lambda *args, **kwargs: None)
    monkeypatch.delenv("ARV_LLM_CONFIG", raising=False)


@pytest.fixture
def offline(monkeypatch, tmp_path):
    monkeypatch.setattr(builtin, "_http_get", _fake_http_get)
    monkeypatch.setenv("ARV_OUTBOX_DIR", str(tmp_path / "outbox"))
    # 本地 .env 可能开启了真实模型；CLI 测试必须离线且确定性。
    monkeypatch.setattr("agent_runtime.cli.load_dotenv", lambda *args, **kwargs: None)
    monkeypatch.delenv("ARV_LLM_CONFIG", raising=False)
    return tmp_path


def _parse_line(out: str, prefix: str) -> str:
    for line in out.splitlines():
        if line.startswith(prefix):
            return line[len(prefix) :].strip()
    raise AssertionError(f"stdout 中没有 {prefix!r}：{out!r}")


def _useradd(capsys, tmp_path, *, role="operator", name="测试用户", users_file=None):
    users_file = users_file if users_file is not None else tmp_path / "users.json"
    command = [
        "useradd",
        "--name",
        name,
        "--role",
        role,
        "--db",
        str(tmp_path / "audit.db"),
        "--users-file",
        str(users_file),
    ]
    rc = main(command)
    out, err = capsys.readouterr()
    username = _parse_line(out, "username: ") if rc == 0 else ""
    token = _parse_line(out, "token: ") if rc == 0 else ""
    return rc, out, err, username, token, users_file


def _run(
    capsys,
    tmp_path,
    *,
    token: str,
    users_file=None,
    task="查资料并总结",
    approval=False,
):
    users_file = users_file if users_file is not None else tmp_path / "users.json"
    command = [
        "run",
        task,
        "--token",
        token,
        "--db",
        str(tmp_path / "audit.db"),
        "--users-file",
        str(users_file),
        "--outbox",
        str(tmp_path / "outbox"),
    ]
    if approval:
        command.append("--approval")
    rc = main(command)
    out, err = capsys.readouterr()
    summary = json.loads(out) if out.strip().startswith("{") else None
    return rc, summary, out, err


def _inspect(capsys, tmp_path, run_id: str, *, events: bool = False):
    command = ["inspect", run_id, "--db", str(tmp_path / "audit.db")]
    if events:
        command.append("--events")
    rc = main(command)
    out, err = capsys.readouterr()
    return rc, out, err


def _approve(capsys, tmp_path, run_id: str, step_id: str, *, token: str, users_file, approve=True):
    users_file = users_file if users_file is not None else tmp_path / "users.json"
    command = [
        "approve",
        run_id,
        step_id,
        "--approve" if approve else "--reject",
        "--token",
        token,
        "--db",
        str(tmp_path / "audit.db"),
        "--users-file",
        str(users_file),
    ]
    rc = main(command)
    out, err = capsys.readouterr()
    summary = json.loads(out) if out.strip().startswith("{") else None
    return rc, summary, out, err


# ------------------------------------------------------------------ 用户管理


def test_useradd_prints_token_once_and_file_has_no_plaintext(tmp_path, capsys):
    rc, out, _err, username, token, users_file = _useradd(capsys, tmp_path)

    assert rc == 0
    assert username.startswith("user_")
    assert token.startswith("agent-runtime_"), "固定前缀避免令牌以 - 开头被 argparse 当成选项"
    assert len(token) >= 20
    assert "只显示这一次" in out
    raw = users_file.read_text(encoding="utf-8")
    assert token not in raw
    assert "token_sha256" in raw
    registry = UserRegistry.load(users_file)
    assert registry.authenticate(token).id == username
    assert registry.authenticate("wrong-token") is None


def test_env_users_file_override(tmp_path, capsys, monkeypatch):
    env_file = tmp_path / "env_users.json"
    monkeypatch.setenv("ARV_USERS_FILE", str(env_file))
    rc = main(["useradd", "--name", "环境用户", "--role", "viewer", "--db", str(tmp_path / "audit.db")])
    assert rc == 0
    assert env_file.exists()
    out = capsys.readouterr().out
    token = _parse_line(out, "token: ")
    assert UserRegistry.load(env_file).authenticate(token) is not None

    flag_file = tmp_path / "flag_users.json"
    rc = main(
        [
            "useradd",
            "--name",
            "命令行用户",
            "--role",
            "viewer",
            "--db",
            str(tmp_path / "audit.db"),
            "--users-file",
            str(flag_file),
        ]
    )
    assert rc == 0
    assert flag_file.exists()
    assert len(json.loads(env_file.read_text(encoding="utf-8"))["users"]) == 1
    assert len(json.loads(flag_file.read_text(encoding="utf-8"))["users"]) == 1


# ------------------------------------------------------------------ 运行与审批


def test_run_completed(offline, tmp_path, capsys):
    rc, _out, _err, _username, token, users_file = _useradd(capsys, tmp_path)
    rc, summary, out, err = _run(capsys, tmp_path, token=token, users_file=users_file)

    assert rc == 0
    assert summary["status"] == "completed"
    assert summary["tool_calls"] == 4
    assert summary["steps"] == {
        "s1": "done",
        "s2": "done",
        "s3": "done",
        "s4": "done",
        "s5": "done",
    }
    assert summary["run_id"].startswith("run_")
    assert len(json.loads(out)["steps"]) == 5
    # 只写临时 outbox
    assert len(list((tmp_path / "outbox").glob("*.json"))) == 1
    assert err == ""


def test_run_waiting_approval_then_approve_then_inspect(offline, tmp_path, capsys):
    rc, _out, _err, _username, token, users_file = _useradd(capsys, tmp_path)
    rc, summary, _out, err = _run(
        capsys, tmp_path, token=token, users_file=users_file, approval=True
    )

    assert rc == 2
    assert summary["status"] == "waiting_approval"
    assert summary["steps"]["s4"] == "awaiting_approval"
    assert "s4" in err and "approve" in err
    run_id = summary["run_id"]

    rc, out, err = _inspect(capsys, tmp_path, run_id)
    assert rc == 0
    state = json.loads(out)
    assert state["status"] == "waiting_approval"
    assert state["pending_approval"] == "s4"
    assert state["approvals"]["s4"]["decision"] is None

    rc, approved, _out, err = _approve(
        capsys, tmp_path, run_id, "s4", token=token, users_file=users_file
    )
    assert rc == 0, err
    assert approved["status"] == "completed"
    assert approved["tool_calls"] == 4

    rc, out, _err = _inspect(capsys, tmp_path, run_id)
    assert rc == 0
    state = json.loads(out)
    assert state["status"] == "completed"
    assert state["approvals"]["s4"]["decision"] == "approved"


def test_viewer_approve_denied(offline, tmp_path, capsys):
    users_file = tmp_path / "users.json"
    rc, _out, _err, _op, operator_token, users_file = _useradd(
        capsys, tmp_path, role="operator", users_file=users_file
    )
    assert rc == 0
    rc, _out, _err, _viewer, viewer_token, users_file = _useradd(
        capsys, tmp_path, role="viewer", name="只读用户", users_file=users_file
    )
    assert rc == 0

    rc, summary, _out, _err = _run(
        capsys, tmp_path, token=operator_token, users_file=users_file, approval=True
    )
    assert rc == 2
    run_id = summary["run_id"]

    rc, _approved, _out, err = _approve(
        capsys, tmp_path, run_id, "s4", token=viewer_token, users_file=users_file
    )
    assert rc == 1
    assert "无权审批" in err

    # 运行仍在等待；运营者可以批准
    rc, _out, _err = _inspect(capsys, tmp_path, run_id)
    assert rc == 0
    assert json.loads(_out)["pending_approval"] == "s4"
    rc, approved, _out, _err = _approve(
        capsys, tmp_path, run_id, "s4", token=operator_token, users_file=users_file
    )
    assert rc == 0
    assert approved["status"] == "completed"


def test_verify_success_and_events_format(offline, tmp_path, capsys):
    _rc, _out, _err, _username, token, users_file = _useradd(capsys, tmp_path)
    rc, summary, _out, _err = _run(capsys, tmp_path, token=token, users_file=users_file)
    assert rc == 0
    run_id = summary["run_id"]

    rc = main(["verify", run_id, "--db", str(tmp_path / "audit.db")])
    out, _err = capsys.readouterr()
    assert rc == 0
    assert "链完整" in out and "条事件" in out  # 事件数

    rc, out, _err = _inspect(capsys, tmp_path, run_id, events=True)
    assert rc == 0
    lines = [line for line in out.splitlines() if line.strip()]
    assert lines
    for line in lines:
        parts = line.split()
        assert len(parts) == 3, line
        int(parts[0])
    assert lines[0].split()[1] == "run.created"


# ------------------------------------------------------------------ 错误路径


def test_unknown_run_errors(offline, tmp_path, capsys):
    _rc, _out, _err, _username, _token, _users_file = _useradd(capsys, tmp_path)

    rc, _out, err = _inspect(capsys, tmp_path, "run_does_not_exist")
    assert rc == 1
    assert "run 不存在" in err

    rc = main(["verify", "run_does_not_exist", "--db", str(tmp_path / "audit.db")])
    _out, err = capsys.readouterr()
    assert rc == 1
    assert "run 不存在" in err


def test_bad_token_exits_one(offline, tmp_path, capsys):
    _rc, _out, _err, _username, _token, users_file = _useradd(capsys, tmp_path)
    rc = main(
        [
            "run",
            "查资料",
            "--token",
            "not-a-real-token",
            "--db",
            str(tmp_path / "audit.db"),
            "--users-file",
            str(users_file),
        ]
    )
    _out, err = capsys.readouterr()
    assert rc == 1
    assert "令牌无效" in err


def test_legacy_commands_still_work(capsys):
    rc = main(["plan", "--task", "调研 MCP 协议的现状"])
    out, _err = capsys.readouterr()
    assert rc == 0
    assert json.loads(out)["steps"]

    rc = main(["doctor"])
    out, _err = capsys.readouterr()
    assert rc == 0
    assert "== env ==" in out

    rc = main(["ledger-demo"])
    out, _err = capsys.readouterr()
    assert rc == 0
    assert "哈希链校验：通过" in out


# ------------------------------------------------------------------ 离线评测


def test_bench_offline_writes_reports(tmp_path, capsys):
    report = tmp_path / "report.md"
    detail = tmp_path / "report.json"
    rc = main(["bench", "--limit", "1", "--out", str(report), "--json", str(detail)])
    out, _err = capsys.readouterr()

    assert rc == 0
    assert "| adapter | 任务数 | 成功率 |" in out
    assert report.exists()
    assert "local" in report.read_text(encoding="utf-8")
    rows = json.loads(detail.read_text(encoding="utf-8"))
    assert len(rows) == 1
    assert rows[0]["adapter"] == "local"

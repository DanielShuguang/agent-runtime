"""跨平台启动配置的回归测试：.env 加载、init 幂等、doctor 输出。"""

from __future__ import annotations

import os
from pathlib import Path

from agent_runtime import config as config_module
from agent_runtime.cli import main
from agent_runtime.config import Config, load_dotenv, sqlite_path


def _clear_arv(monkeypatch) -> None:
    for key in list(os.environ):
        if key.startswith("ARV_"):
            monkeypatch.delenv(key, raising=False)


def test_load_dotenv_does_not_override_real_env(tmp_path: Path, monkeypatch) -> None:
    _clear_arv(monkeypatch)
    monkeypatch.setenv("ARV_ORG_ID", "from-shell")
    env_file = tmp_path / ".env"
    env_file.write_text(
        "# 注释\nARV_ORG_ID=from-file\nARV_DATABASE_URL=sqlite:///./x.db\n",
        encoding="utf-8",
    )
    load_dotenv(env_file)
    assert os.environ["ARV_ORG_ID"] == "from-shell"
    assert os.environ["ARV_DATABASE_URL"] == "sqlite:///./x.db"
    assert config_module.dotenv_file() == env_file


def test_config_from_env_reads_dotenv(tmp_path: Path, monkeypatch) -> None:
    _clear_arv(monkeypatch)
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("ARV_ORG_ID=file-org\nARV_STEP_TIMEOUT_S=42\n", encoding="utf-8")
    cfg = Config.from_env()
    assert cfg.org_id == "file-org"
    assert cfg.step_timeout_s == 42


def test_sqlite_path() -> None:
    assert str(sqlite_path("sqlite:///./.data/a.db")) == ".data\\a.db" or str(
        sqlite_path("sqlite:///./.data/a.db")
    ) == ".data/a.db"
    assert sqlite_path("sqlite:////tmp/a.db") is not None
    assert sqlite_path("postgresql://localhost/db") is None
    assert sqlite_path("sqlite:///:memory:") is None


def test_init_is_idempotent_and_force_overwrites(tmp_path: Path, monkeypatch) -> None:
    _clear_arv(monkeypatch)
    monkeypatch.chdir(tmp_path)
    assert main(["init"]) == 0
    env_file = tmp_path / ".env"
    assert env_file.is_file() and (tmp_path / ".data").is_dir()
    env_file.write_text("ARV_ORG_ID=自定义\n", encoding="utf-8")
    assert main(["init"]) == 0
    assert "自定义" in env_file.read_text(encoding="utf-8")
    assert main(["init", "--force"]) == 0
    assert "自定义" not in env_file.read_text(encoding="utf-8")


def test_doctor_reports_config_and_db_dir(tmp_path: Path, monkeypatch, capsys) -> None:
    _clear_arv(monkeypatch)
    monkeypatch.chdir(tmp_path)
    assert main(["doctor"]) == 0
    out, _err = capsys.readouterr()
    assert "== env ==" in out
    assert "db dir" in out
    assert "platform" in out

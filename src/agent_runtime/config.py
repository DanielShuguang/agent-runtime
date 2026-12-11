"""边界信封与运行时配置。

所有"范围上限"集中在这里，超限就应当报错而不是静默放行——这是 `docs/00-overview.md`
里"信封"的可执行版本。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

#: 最近一次成功加载的 ``.env`` 文件，供 ``doctor`` 展示（未加载则为 ``None``）。
DOTENV_FILE: Path | None = None


@dataclass(frozen=True, slots=True)
class Envelope:
    """边界信封。默认值即项目承诺的上限，超出需要重新评估架构。"""

    max_users: int = 50
    max_orgs: int = 1
    max_tools: int = 10
    max_mcp_servers: int = 3
    max_steps_per_run: int = 100
    max_run_seconds: int = 2 * 60 * 60
    max_runs_per_day: int = 2000

    def as_dict(self) -> dict[str, object]:
        """给 ``doctor`` 与评测报告用：把信封上限原样打印出来。"""
        return {
            "max_users": self.max_users,
            "max_orgs": self.max_orgs,
            "max_tools": self.max_tools,
            "max_mcp_servers": self.max_mcp_servers,
            "max_steps_per_run": self.max_steps_per_run,
            "max_run_seconds": self.max_run_seconds,
            "max_runs_per_day": self.max_runs_per_day,
        }

    def check_run(self, *, steps: int, user_id: str, org_id: str) -> None:
        """提交任务前的前置校验。

        TODO(M5): 接入真实用户表后，users/orgs 的校验改为查库；当前只做结构校验。
        """
        if not user_id:
            raise ValueError("user_id 不能为空：权限隔离从第一行代码开始（见 docs/01）")
        if not org_id:
            raise ValueError("org_id 不能为空")
        if steps > self.max_steps_per_run:
            raise ValueError(
                f"步数 {steps} 超过信封上限 {self.max_steps_per_run}；超限请先评估架构（docs/00）"
            )

    def check_new_tenant(self, *, users: int, orgs: int, user_exists: bool, org_exists: bool) -> None:
        """校验新增用户/组织是否仍在信封内；已存在的租户不占新名额。"""
        if not user_exists and users >= self.max_users:
            raise ValueError(
                f"用户数已达信封上限 {self.max_users}；新增用户需要重新评估架构（docs/00）"
            )
        if not org_exists and orgs >= self.max_orgs:
            raise ValueError(
                f"组织数已达信封上限 {self.max_orgs}；新增组织需要重新评估架构（docs/00）"
            )

    def check_tools(self, count: int) -> None:
        """校验单次运行可用的工具数量。"""
        if count > self.max_tools:
            raise ValueError(
                f"可用工具 {count} 个超过信封上限 {self.max_tools}；请收窄工具集（docs/00）"
            )

    def check_mcp_servers(self, count: int) -> None:
        """校验接入的 MCP server 数量。"""
        if count > self.max_mcp_servers:
            raise ValueError(
                f"MCP server {count} 个超过信封上限 {self.max_mcp_servers}；请拆分部署（docs/00）"
            )

    def check_runs_per_day(self, used: int) -> None:
        """校验当天已创建的 run 数（UTC 自然日）。"""
        if used >= self.max_runs_per_day:
            raise ValueError(
                f"今日 run 数已达信封上限 {self.max_runs_per_day}；请扩容或次日再试（docs/00）"
            )


def _env_int(name: str, default: object) -> int:
    """读取整数环境变量；为空用默认值，非法值给出中文错误而不是裸 ValueError。"""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return int(default)  # type: ignore[arg-type]
    try:
        return int(raw)
    except ValueError:
        raise ValueError(f"{name} 必须是整数，当前值：{raw!r}") from None


@dataclass(slots=True)
class Config:
    """运行配置。环境变量前缀 ``ARV_``。

    注意：``slots=True`` 的 dataclass 里，类属性是 ``member_descriptor`` 而不是默认值，
    所以 ``from_env`` **不能**用 ``cls.step_timeout_s`` 取默认值（会抛 TypeError）。
    默认值统一放 :data:`DEFAULTS`。
    """

    database_url: str = "sqlite:///./.data/audit.db"
    restate_url: str = "http://localhost:8080"
    restate_admin_url: str = "http://localhost:9070"
    org_id: str = "default"
    envelope: Envelope = field(default_factory=Envelope)
    # 单步最长等待（LLM + 工具），超时后由 steps 层转成可重试失败
    step_timeout_s: int = 300
    # 审批挂起的最长时间；超时必须有出口（拒绝），不能无限悬挂
    approval_timeout_s: int = 24 * 60 * 60

    @classmethod
    def from_env(cls) -> Config:
        # 先加载 .env，再读环境变量：真实环境变量优先，不覆盖已有值。
        load_dotenv()
        d = DEFAULTS
        return cls(
            database_url=os.getenv("ARV_DATABASE_URL", d["database_url"]),
            restate_url=os.getenv("ARV_RESTATE_URL", d["restate_url"]),
            restate_admin_url=os.getenv("ARV_RESTATE_ADMIN_URL", d["restate_admin_url"]),
            org_id=os.getenv("ARV_ORG_ID", d["org_id"]),
            step_timeout_s=_env_int("ARV_STEP_TIMEOUT_S", d["step_timeout_s"]),
            approval_timeout_s=_env_int("ARV_APPROVAL_TIMEOUT_S", d["approval_timeout_s"]),
        )


#: 与 :class:`Config` 字段一一对应；``from_env`` 的默认值来源。
DEFAULTS: dict[str, object] = {
    "database_url": "sqlite:///./.data/audit.db",
    "restate_url": "http://localhost:8080",
    "restate_admin_url": "http://localhost:9070",
    "org_id": "default",
    "step_timeout_s": 300,
    "approval_timeout_s": 24 * 60 * 60,
}


def load_dotenv(path: str | Path | None = None) -> Path | None:
    """加载 ``.env`` 文件（纯标准库，无第三方依赖）。

    查找顺序：显式传入的 ``path`` → 环境变量 ``ARV_ENV_FILE`` → 当前目录 ``.env``。
    已存在的环境变量优先，不会被文件覆盖，方便临时用命令行覆盖配置。
    文件不存在时返回 ``None``，不报错。
    """
    global DOTENV_FILE
    if path is not None:
        candidate = Path(path)
    else:
        configured = os.getenv("ARV_ENV_FILE")
        candidate = Path(configured) if configured else Path(".env")
    if not candidate.is_file():
        return None
    for line in candidate.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export ") :].strip()
        if not key or not all(ch.isalnum() or ch == "_" for ch in key):
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key not in os.environ:
            os.environ[key] = value
    DOTENV_FILE = candidate
    return candidate


def dotenv_file() -> Path | None:
    """返回最近一次加载的 ``.env`` 路径；未加载返回 ``None``。"""
    return DOTENV_FILE


def sqlite_path(url: str) -> Path | None:
    """把 ``sqlite:///`` URL 还原成文件路径；非 SQLite 或内存库返回 ``None``。"""
    prefix = "sqlite:///"
    if not url.startswith(prefix):
        return None
    raw = url[len(prefix) :]
    if not raw or raw == ":memory:":
        return None
    return Path(raw)

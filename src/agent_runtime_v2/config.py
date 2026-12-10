"""边界信封与运行时配置。

所有"范围上限"集中在这里，超限就应当报错而不是静默放行——这是 `docs/00-overview.md`
里"信封"的可执行版本。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field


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


@dataclass(slots=True)
class Config:
    """运行配置。环境变量前缀 ``ARV2_``。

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
        d = DEFAULTS
        return cls(
            database_url=os.getenv("ARV2_DATABASE_URL", d["database_url"]),
            restate_url=os.getenv("ARV2_RESTATE_URL", d["restate_url"]),
            restate_admin_url=os.getenv("ARV2_RESTATE_ADMIN_URL", d["restate_admin_url"]),
            org_id=os.getenv("ARV2_ORG_ID", d["org_id"]),
            step_timeout_s=int(os.getenv("ARV2_STEP_TIMEOUT_S", d["step_timeout_s"])),
            approval_timeout_s=int(os.getenv("ARV2_APPROVAL_TIMEOUT_S", d["approval_timeout_s"])),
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

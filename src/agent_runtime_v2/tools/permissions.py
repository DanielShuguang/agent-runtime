"""用户、角色与工具白名单（第 5 条需求：权限隔离）。

三条硬规则：

1. **默认拒绝**：角色策略里没列出的工具不可调用。MCP 工具无法从 schema 判断副作用，
   默认只有 ``admin`` 能用，需要显式授权（``extra_tools``）才放开给其他角色。
2. **组织边界**：认证出来的用户只属于一个 org；跨 org 的 run 查询、审批一律拒绝。
3. **令牌不落明文**：注册时只存 ``sha256(token)``，比对用常量时间比较。

角色只分三档，刻意不引入更细的 RBAC——信封是"单组织 ≤50 人"，
细粒度授权会让审计与测试的复杂度超过收益（见 docs/00 的非目标）。
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum


class Role(StrEnum):
    """角色。数值越大权限越高，便于比较与审批门槛判断。"""

    VIEWER = "viewer"
    OPERATOR = "operator"
    ADMIN = "admin"


_RANK = {Role.VIEWER: 0, Role.OPERATOR: 1, Role.ADMIN: 2}

#: 只读工具：任何角色都能用。
READ_ONLY_TOOLS: frozenset[str] = frozenset({"web_search", "fetch_page", "summarize"})

#: 操作员工具：只读 + 有副作用但可审批的工具。
OPERATOR_TOOLS: frozenset[str] = READ_ONLY_TOOLS | {"send_email"}


@dataclass(frozen=True, slots=True)
class User:
    """一个已认证用户。``org_id`` 是数据分区键，所有查询都必须带上它。"""

    id: str
    org_id: str
    role: Role = Role.VIEWER
    display_name: str = ""

    @property
    def rank(self) -> int:
        return _RANK[self.role]


def hash_token(token: str) -> str:
    """令牌摘要。用 sha256 足够（令牌本身是高熵随机串，不需要慢哈希）。"""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@dataclass(slots=True)
class UserRegistry:
    """内存用户表。生产版应换成数据库 + 缓存，接口保持不变。

    注册返回**明文令牌**（只此一次），表里只留摘要——这是"令牌不落明文"的实现位置。
    """

    _users: dict[str, User] = field(default_factory=dict)
    _token_hashes: dict[str, str] = field(default_factory=dict)
    _extra_tools: dict[str, frozenset[str]] = field(default_factory=dict)
    _denied_tools: dict[str, frozenset[str]] = field(default_factory=dict)

    def add_user(
        self,
        user: User,
        *,
        token: str | None = None,
        extra_tools: Iterable[str] = (),
        denied_tools: Iterable[str] = (),
    ) -> str:
        """注册用户并返回令牌。``user.id`` 全局唯一（信封下也不会重名）。"""
        if user.id in self._users:
            raise ValueError(f"用户已存在：{user.id}")
        if not user.org_id:
            raise ValueError("org_id 不能为空")
        plain = token or secrets.token_urlsafe(24)
        if len(plain) < 8:
            raise ValueError("令牌长度至少 8 个字符")
        self._users[user.id] = user
        self._token_hashes[user.id] = hash_token(plain)
        self._extra_tools[user.id] = frozenset(extra_tools)
        self._denied_tools[user.id] = frozenset(denied_tools)
        return plain

    def authenticate(self, token: str) -> User | None:
        """按令牌认证。用常量时间比较，避免计时侧信道。"""
        if not token:
            return None
        digest = hash_token(token)
        for user_id, stored in self._token_hashes.items():
            if hmac.compare_digest(stored, digest):
                return self._users[user_id]
        return None

    def get(self, user_id: str) -> User | None:
        return self._users.get(user_id)

    def users_in_org(self, org_id: str) -> list[User]:
        return [u for u in self._users.values() if u.org_id == org_id]

    def allowed_tools(
        self,
        user: User,
        *,
        available: Iterable[str] | None = None,
    ) -> frozenset[str]:
        """算出该用户可调用的工具集合。

        ``available`` 是网关注册的工具名；管理员理应能用到"所有已注册工具"，
        而不是写死的一份清单。未注册的工具名不会出现在结果里。
        """
        if user.role is Role.ADMIN:
            base: set[str] = set(available) if available is not None else set(OPERATOR_TOOLS)
        elif user.role is Role.OPERATOR:
            base = set(OPERATOR_TOOLS)
        else:
            base = set(READ_ONLY_TOOLS)
        if available is not None:
            base &= set(available)
        base |= set(self._extra_tools.get(user.id, frozenset()))
        base -= set(self._denied_tools.get(user.id, frozenset()))
        return frozenset(base)

    def can_approve(self, user: User) -> bool:
        """操作员与管理员可审批；viewer 只能看。"""
        return user.rank >= _RANK[Role.OPERATOR]

    def require_same_org(self, user: User, org_id: str) -> None:
        if not org_id or user.org_id != org_id:
            raise PermissionError(f"{user.id} 无权访问 org={org_id or '<empty>'} 的数据")

    def as_public_dict(self) -> list[dict[str, str]]:
        """给 CLI/观测用：不含任何令牌信息。"""
        return [
            {
                "id": u.id,
                "org_id": u.org_id,
                "role": str(u.role),
                "display_name": u.display_name,
            }
            for u in sorted(self._users.values(), key=lambda item: item.id)
        ]


def tool_policy_snapshot(registry: UserRegistry) -> Mapping[str, list[str]]:
    """按角色输出策略快照，供报告与 ``doctor`` 展示。"""
    return {
        str(Role.VIEWER): sorted(READ_ONLY_TOOLS),
        str(Role.OPERATOR): sorted(OPERATOR_TOOLS),
        str(Role.ADMIN): ["*（所有已注册工具）"],
    }

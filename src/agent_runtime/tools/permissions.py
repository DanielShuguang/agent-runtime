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
import json
import os
import secrets
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any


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
        # 固定前缀保证令牌永远不会以 "-" 开头；否则 CLI 的 ``--token -abc`` 会被
        # argparse 当成未知选项，产生难以复现的"缺参数"错误。
        plain = token or "agent-runtime_" + secrets.token_urlsafe(24)
        if len(plain) < 8:
            raise ValueError("令牌长度至少 8 个字符")
        token_digest = hash_token(plain)
        if token_digest in self._token_hashes.values():
            # 两个用户共用令牌会让 authenticate 返回第一个命中者，等于身份混淆。
            raise ValueError("令牌已被其他用户使用，请换一个")
        self._users[user.id] = user
        self._token_hashes[user.id] = token_digest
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

    # ------------------------------------------------------------------ 序列化
    # CLI 需要把用户表落盘（``.data/users.json``）。明文令牌从不进状态，只存 sha256。
    def to_state(self) -> dict[str, Any]:
        """导出可 JSON 化的状态：公开字段 + 令牌摘要 + 工具覆盖，不含明文令牌。"""
        return {
            "version": 1,
            "users": [
                {
                    "id": u.id,
                    "org_id": u.org_id,
                    "role": str(u.role),
                    "display_name": u.display_name,
                    "token_sha256": self._token_hashes.get(u.id, ""),
                    "extra_tools": sorted(self._extra_tools.get(u.id, frozenset())),
                    "denied_tools": sorted(self._denied_tools.get(u.id, frozenset())),
                }
                for u in sorted(self._users.values(), key=lambda item: item.id)
            ],
        }

    @classmethod
    def from_state(cls, state: Mapping[str, Any]) -> UserRegistry:
        """从 :meth:`to_state` 的结果恢复。结构不合法时抛中文 ``ValueError``。"""
        if not isinstance(state, Mapping):
            raise ValueError("用户状态必须是 JSON 对象")  # noqa: TRY004 - 坏文件统一 ValueError
        raw_users = state.get("users")
        if not isinstance(raw_users, list):
            raise ValueError("用户状态缺少 users 列表")  # noqa: TRY004 - 坏文件统一 ValueError
        registry = cls()
        for index, item in enumerate(raw_users, start=1):
            if not isinstance(item, Mapping):
                raise ValueError(f"第 {index} 个用户不是 JSON 对象")  # noqa: TRY004
            raw_id = item.get("id")
            if not isinstance(raw_id, str) or not raw_id:
                raise ValueError(f"第 {index} 个用户缺少 id")
            if raw_id in registry._users:
                raise ValueError(f"用户 id 重复：{raw_id}")
            raw_org = item.get("org_id")
            if not isinstance(raw_org, str) or not raw_org:
                raise ValueError(f"用户 {raw_id} 缺少 org_id")
            try:
                role = Role(str(item.get("role", "")))
            except ValueError as exc:
                raise ValueError(f"用户 {raw_id} 的角色非法：{item.get('role')!r}") from exc
            display_name = item.get("display_name", "")
            if not isinstance(display_name, str):
                raise ValueError(  # noqa: TRY004 - 坏文件统一 ValueError
                    f"用户 {raw_id} 的 display_name 必须是字符串"
                )
            token_hash = item.get("token_sha256")
            if not isinstance(token_hash, str) or not token_hash:
                raise ValueError(f"用户 {raw_id} 缺少 token_sha256")
            registry._users[raw_id] = User(
                id=raw_id,
                org_id=raw_org,
                role=role,
                display_name=display_name,
            )
            registry._token_hashes[raw_id] = token_hash
            registry._extra_tools[raw_id] = _tool_set(item.get("extra_tools"), raw_id, "extra_tools")
            registry._denied_tools[raw_id] = _tool_set(
                item.get("denied_tools"), raw_id, "denied_tools"
            )
        return registry

    def save(self, path: str | Path) -> None:
        """把用户表写成 UTF-8 JSON；权限位 0o600 尽力而为（Windows 上可能不生效）。"""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self.to_state(), ensure_ascii=False, indent=2) + "\n"
        target.write_text(payload, encoding="utf-8")
        try:
            os.chmod(target, 0o600)
        except OSError:  # pragma: no cover - 某些文件系统/Windows 不支持
            pass

    @classmethod
    def load(cls, path: str | Path) -> UserRegistry:
        """读取 :meth:`save` 写出的文件；坏文件统一抛中文 ``ValueError``。"""
        target = Path(path)
        try:
            raw = target.read_text(encoding="utf-8")
        except FileNotFoundError as exc:
            raise ValueError(f"用户文件不存在：{target}") from exc
        except OSError as exc:
            raise ValueError(f"无法读取用户文件 {target}：{exc}") from exc
        try:
            state = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"用户文件不是合法 JSON：{target}（{exc.msg}）") from exc
        return cls.from_state(state)


def _tool_set(raw: Any, user_id: str, field_name: str) -> frozenset[str]:
    if raw is None:
        return frozenset()
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        raise ValueError(f"用户 {user_id} 的 {field_name} 必须是字符串列表")
    return frozenset(raw)


def tool_policy_snapshot(registry: UserRegistry) -> Mapping[str, list[str]]:
    """按角色输出策略快照，供报告与 ``doctor`` 展示。"""
    return {
        str(Role.VIEWER): sorted(READ_ONLY_TOOLS),
        str(Role.OPERATOR): sorted(OPERATOR_TOOLS),
        str(Role.ADMIN): ["*（所有已注册工具）"],
    }

"""SQLite 存储基座：连接、事务、核心表结构。

为什么单独一层：
- 账本、副作用表、journal 三处都要"在**一个**事务里读上一条再写这一条"，
  各自拼连接就会出现"不同连接、不同隔离级别、不同 PRAGMA"的隐性差异；
- 测试要能在 ``:memory:`` 与临时文件之间切换，生产要能用 WAL + ``synchronous=FULL``，
  这些差异收敛在 :class:`Database` 一个地方。

设计约束（对应 ADR-004）：
- 单实例、单写者。写事务一律 ``BEGIN IMMEDIATE``，让 SQLite 立刻拿写锁，
  避免"先读后写"在两个连接间升级锁时死锁。
- 连接用 ``isolation_level=None``（自动提交），事务边界由 :meth:`Database.tx` 显式控制，
  不依赖 sqlite3 模块的隐式事务行为。
- 查询字段一律走 SQL，不假设 payload 里的键是列（早期实现踩过 ``no such column``）。
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Self

#: 核心表结构。所有实现（账本 / 副作用 / journal / 信号）共用一份，避免 DDL 漂移。
CORE_SCHEMA = """
-- 审计事件：append-only + 哈希链（I1–I3）
CREATE TABLE IF NOT EXISTS events (
    run_id      TEXT NOT NULL,
    seq         INTEGER NOT NULL,
    type        TEXT NOT NULL,
    at          TEXT NOT NULL,
    actor       TEXT NOT NULL,
    payload     TEXT NOT NULL,
    prev_digest TEXT NOT NULL,
    digest      TEXT NOT NULL,
    org_id      TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (run_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_events_type ON events (run_id, type);

-- 副作用表：Restate 保证"不重复执行"，但外部世界不知道；幂等键是对外保险。
-- result 存完整返回值，重放命中时直接复用（含 deduped 标记由网关补）。
CREATE TABLE IF NOT EXISTS side_effects (
    idempotency_key TEXT PRIMARY KEY,
    channel         TEXT NOT NULL,
    result          TEXT NOT NULL DEFAULT 'null',
    created_at      TEXT NOT NULL,
    external_id     TEXT
);

-- durable 执行日志：与审计账本分离（ADR-006）。seq 只用于稳定排序与调试。
CREATE TABLE IF NOT EXISTS journal (
    run_id     TEXT NOT NULL,
    step_key   TEXT NOT NULL,
    seq        INTEGER NOT NULL,
    result     TEXT NOT NULL DEFAULT 'null',
    created_at TEXT NOT NULL,
    PRIMARY KEY (run_id, step_key)
);

-- 审批信号：durable promise 的落地形态。未消费的信号在恢复时被读到。
CREATE TABLE IF NOT EXISTS signals (
    run_id     TEXT NOT NULL,
    name       TEXT NOT NULL,
    payload    TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    consumed_at TEXT,
    PRIMARY KEY (run_id, name)
);

-- 运行登记：只为"列出 run / 按用户过滤"服务，权威状态仍由 events 折叠。
CREATE TABLE IF NOT EXISTS runs (
    run_id     TEXT PRIMARY KEY,
    org_id     TEXT NOT NULL DEFAULT '',
    user_id    TEXT NOT NULL DEFAULT '',
    task       TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_runs_user ON runs (org_id, user_id);
"""


def parse_url(url: str) -> str:
    """把 ``sqlite:///path`` 解析为文件系统路径。

    支持三种写法：``sqlite:///./.data/audit.db``、``sqlite:///:memory:``、裸路径。
    其他协议直接报错——本项目只承诺 SQLite 起步（ADR-004），静默降级会掩盖配置错误。
    """
    if url.startswith("sqlite:///"):
        raw = url[len("sqlite:///") :]
    elif url.startswith("sqlite:"):
        raw = url[len("sqlite:") :]
    elif "://" in url:
        raise ValueError(f"不支持的数据库协议：{url}（当前仅支持 sqlite）")
    else:
        raw = url
    return raw or ":memory:"


class Database:
    """单连接、可重入锁保护的 SQLite 封装。

    ``:memory:`` 每个连接是一份独立数据库，因此测试里多个组件必须共享**同一个** Database 实例；
    文件库则允许每个进程各建一个连接，靠 SQLite 文件锁串行化写事务。
    """

    def __init__(self, url: str = "sqlite:///./.data/audit.db", *, timeout_s: float = 10.0) -> None:
        self.url = url
        self.path = parse_url(url)
        if self.path != ":memory:":
            Path(self.path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            self.path,
            timeout=timeout_s,
            isolation_level=None,  # 事务由 tx() 显式控制
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute("PRAGMA busy_timeout = 10000")
        if self.path != ":memory:":
            # WAL 提升读写并发；FULL 保证提交即落盘，崩溃演练才有意义。
            self._conn.execute("PRAGMA journal_mode = WAL")
            self._conn.execute("PRAGMA synchronous = FULL")
        self._conn.executescript(CORE_SCHEMA)

    @property
    def connection(self) -> sqlite3.Connection:
        """只读探针/测试用。业务代码请走 :meth:`tx`。"""
        return self._conn

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Cursor]:
        """写事务：``BEGIN IMMEDIATE`` → 执行 → 提交/回滚。

        同进程内的并发由 ``RLock`` 串行化；跨进程由 SQLite 写锁 + ``busy_timeout`` 串行化。
        """
        with self._lock:
            cur = self._conn.cursor()
            # 同一连接上的嵌套 tx：SQLite 不支持嵌套 BEGIN，用 SAVEPOINT 表达
            # "内层失败只回滚内层"。否则在 tx 里调用会开 tx 的辅助函数会直接报错，
            # 甚至把外层已写入的行一起回滚。
            nested = self._conn.in_transaction
            savepoint = f"agent_runtime_sp_{id(cur)}"
            cur.execute(f"SAVEPOINT {savepoint}" if nested else "BEGIN IMMEDIATE")
            try:
                yield cur
            except BaseException:
                if nested:
                    cur.execute(f"ROLLBACK TO {savepoint}")
                    cur.execute(f"RELEASE {savepoint}")
                else:
                    cur.execute("ROLLBACK")
                raise
            else:
                cur.execute(f"RELEASE {savepoint}" if nested else "COMMIT")
            finally:
                cur.close()

    def query(self, sql: str, params: tuple[object, ...] = ()) -> list[sqlite3.Row]:
        """只读查询。不加锁也能读到已提交数据；加锁保证同一连接内不与写事务交叉。"""
        with self._lock:
            cur = self._conn.execute(sql, params)
            try:
                return cur.fetchall()
            finally:
                cur.close()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

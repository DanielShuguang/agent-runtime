"""本地 durable 内核：模拟 Restate 的两条保证——**只执行一次**、**休眠即暂停**。

真实 Restate 把日志放在服务端；这里放在同一个 SQLite 里（``journal`` 表），
语义上与 ``ctx.run(name, action)`` 对齐：同名结果命中就直接返回，不再执行 action。
差别只在故障域：本机磁盘坏了，日志和副作用一起坏；生产用 Restate 时二者分离。
这个差别写进 docs/10-restate-adapter.md，不藏着。

为什么不用内存字典记录"已执行"？因为评测要杀进程（模拟第 4 条需求），
内存里的一切都没了——持久化日志是唯一能跨进程恢复的东西。
"""

from __future__ import annotations

import json
import time
from collections.abc import Awaitable, Callable
from typing import Any

from ..audit.db import Database
from ..audit.ledger import Ledger


class Suspended(Exception):
    """本轮无事可做：等待外部信号（人工审批）。由编排层转成"暂停"状态，而不是失败。"""

    def __init__(self, name: str) -> None:
        super().__init__(f"等待信号：{name}")
        self.name = name


class WorkerCrash(RuntimeError):
    """模拟进程在执行工具时崩溃（测试用：在工具调用中途打断）。"""


class Journal:
    """durable 执行日志：``(run_id, step_key) -> JSON 结果``，先写者优先。"""

    def __init__(self, db: Database) -> None:
        self.db = db

    def get_row(self, run_id: str, step_key: str) -> tuple[bool, Any]:
        """返回 ``(是否存在, 值)``——需要区分"没执行过"与"执行结果是 null"。"""
        rows = self.db.query(
            "SELECT result FROM journal WHERE run_id = ? AND step_key = ?",
            (run_id, step_key),
        )
        if not rows:
            return False, None
        return True, json.loads(rows[0]["result"])

    def get(self, run_id: str, step_key: str) -> Any:
        found, value = self.get_row(run_id, step_key)
        return value if found else None

    def put(self, run_id: str, step_key: str, value: Any) -> bool:
        """写入并返回是否真的插入（已存在返回 False，值保持不变）。"""
        payload = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
        with self.db.tx() as cur:
            row = cur.execute(
                "SELECT coalesce(max(seq), 0) AS m FROM journal WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            seq = int(row["m"]) + 1
            cur.execute(
                "INSERT OR IGNORE INTO journal (run_id, step_key, seq, result, created_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (run_id, step_key, seq, payload, time.time()),
            )
            return cur.rowcount > 0

    def has(self, run_id: str, step_key: str) -> bool:
        return bool(self.db.query(
            "SELECT 1 FROM journal WHERE run_id = ? AND step_key = ?", (run_id, step_key)
        ))

    def count(self, run_id: str) -> int:
        rows = self.db.query(
            "SELECT count(*) AS c FROM journal WHERE run_id = ?", (run_id,)
        )
        return int(rows[0]["c"])


class LocalDurableContext:
    """与 Restate ``Context`` 同签名的最小实现，供本地评测与开发使用。

    约定：
    - ``run`` 是**确定性重放点**——同一次运行、同一个 name，action 至多执行一次；
    - ``promise`` 是**等待点**——没有信号时抛 :class:`Suspended`，进程可以安全退出；
      调用方（orchestrator）收到 Suspended 就把 run 标成 waiting，等信号到了再 resume。

    注意：``run`` 的 name 在同一个 run 内必须唯一。Restate 同样要求名字确定，
    否则重放时对不上号。这里用 ``(run_id, name)`` 做主键，天然把要求落成约束。
    """

    def __init__(self, db: Database, run_id: str, ledger: Ledger | None = None) -> None:
        self.db = db
        self.run_id = run_id
        self.ledger = ledger
        self.journal = Journal(db)
        #: 本次调用是否命中过日志（可观测性用）。
        self.replayed = False

    async def run(
        self,
        name: str,
        action: Callable[..., Any] | Callable[..., Awaitable[Any]],
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        """执行（或重放）一个 durable 步骤。action 可以是同步或异步函数。"""
        found, value = self.journal.get_row(self.run_id, name)
        if found:
            self.replayed = True
            return value
        result = action(*args, **kwargs)
        if hasattr(result, "__await__"):
            result = await result
        # 与 Restate 一致：结果必须可序列化。不可序列化的部分会被 str()。
        normalized = json.loads(json.dumps(result, default=str, ensure_ascii=False))
        inserted = self.journal.put(self.run_id, name, normalized)
        if not inserted:
            # 并发/重放竞争：以先写入的为准。
            self.replayed = True
            found, stored = self.journal.get_row(self.run_id, name)
            return stored if found else normalized
        return normalized

    async def promise(self, name: str, timeout_s: float | None = None) -> Any:
        """等待外部信号；没有信号就抛出 :class:`Suspended`。

        超时点持久化在 journal 里，因此进程重启不会把超时时钟重置（否则一次崩溃就能
        把 24 小时的审批继续延长 24 小时）。超时后抛 ``TimeoutError``，由调用方决定
        是否把它解释成"默认拒绝"。
        """
        # 先看 journal：信号一旦被消费，payload 必须还能被重放拿到。
        if self.journal.has(self.run_id, f"promise_payload:{name}"):
            return self.journal.get(self.run_id, f"promise_payload:{name}")
        payload = self._consume_signal(name)
        if payload is not None:
            return payload
        deadline_key = f"promise_deadline:{name}"
        found, stored = self.journal.get_row(self.run_id, deadline_key)
        now = time.time()
        if not found:
            deadline = None if timeout_s is None else now + float(timeout_s)
            self.journal.put(self.run_id, deadline_key, {"deadline": deadline})
            found, stored = self.journal.get_row(self.run_id, deadline_key)
        deadline = (stored or {}).get("deadline")
        if deadline is not None and now >= float(deadline):
            raise TimeoutError(f"等待信号 {name} 超过 {timeout_s} 秒（截止 {deadline:.0f}）")
        raise Suspended(name)

    def _consume_signal(self, name: str) -> Any | None:
        """原子地消费一个信号，并把 payload 持久化到 journal。

        - ``UPDATE ... WHERE consumed_at IS NULL`` + 检查 ``rowcount``：避免两个
          worker 同时读到同一行、各自当"获批"，从而重复执行后续副作用；
        - 消费与 journal 写入在**同一个事务**里：如果只消费不记账，进程在
          ``approval.resolved`` 落账前崩溃，人工批准会被永久丢掉，最终被当成超时拒绝。
        """
        with self.db.tx() as cur:
            rows = cur.execute(
                "SELECT rowid AS rid, payload FROM signals"
                " WHERE run_id = ? AND name = ? AND consumed_at IS NULL"
                " ORDER BY created_at LIMIT 1",
                (self.run_id, name),
            ).fetchall()
            if not rows:
                return None
            row = rows[0]
            cur.execute(
                "UPDATE signals SET consumed_at = ?"
                " WHERE rowid = ? AND consumed_at IS NULL",
                (time.time(), row["rid"]),
            )
            if cur.rowcount != 1:
                # 竞争者已经先消费；本次当作"没有拿到信号"，等重放从 journal 取。
                return None
            payload = json.loads(row["payload"])
            max_row = cur.execute(
                "SELECT coalesce(max(seq), 0) AS m FROM journal WHERE run_id = ?",
                (self.run_id,),
            ).fetchone()
            cur.execute(
                "INSERT OR IGNORE INTO journal (run_id, step_key, seq, result, created_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (
                    self.run_id,
                    f"promise_payload:{name}",
                    int(max_row["m"]) + 1,
                    json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str),
                    time.time(),
                ),
            )
        return payload

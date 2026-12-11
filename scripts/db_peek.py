"""临时排查脚本：直接读审计库，确认事件写到了哪个文件。

用法：python scripts/db_peek.py <db路径>
"""

import sqlite3
import sys

db = sys.argv[1]
con = sqlite3.connect(f"file:{db}?mode=rw", uri=True)
try:
    if len(sys.argv) > 2:
        run_id = sys.argv[2]
        rows = con.execute(
            "SELECT seq, type, payload FROM events WHERE run_id=? ORDER BY seq", (run_id,)
        ).fetchall()
        for seq, etype, payload in rows:
            print(seq, etype, payload)
        raise SystemExit(0)
    total, max_seq = con.execute("SELECT count(*), max(seq) FROM events").fetchone()
    print(f"events={total} max_seq={max_seq}")
    rows = con.execute(
        "SELECT run_id, type, seq FROM events ORDER BY seq DESC LIMIT 8"
    ).fetchall()
    for row in rows:
        print(row)
finally:
    con.close()

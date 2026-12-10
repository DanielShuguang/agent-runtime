"""把 Restate 适配层跑成一个本地 HTTP endpoint（供 Restate 服务端注册）。

用法（Windows 侧，在项目根目录）：

    .venv/Scripts/python.exe -X utf8 scripts/restate_serve.py --port 9080

启动后，在 WSL 里把 ``http://<Windows 主机 IP>:9080`` 注册为 deployment，例如：

    curl -X POST http://localhost:9070/deployments \
         -H 'content-type: application/json' \
         -d '{"uri":"http://172.20.0.1:9080"}'

脚本本身不联网、不注册；只负责把 ``restate_app:app`` 用 uvicorn 托管。
数据默认写到 ``.data/restate-smoke.db``，避免污染 CLI 的审计库。
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="托管 Restate 适配层 endpoint")
    parser.add_argument("--host", default="0.0.0.0", help="监听地址（默认 0.0.0.0）")
    parser.add_argument("--port", type=int, default=9080, help="监听端口（默认 9080）")
    parser.add_argument(
        "--db",
        default=None,
        help="审计库路径或 sqlite:// URL（默认 .data/restate-smoke.db）",
    )
    parser.add_argument("--log-level", default="info", help="uvicorn 日志级别")
    args = parser.parse_args(argv)

    root = Path(__file__).resolve().parents[1]
    # 允许不安装（未 `pip install -e .`）时直接运行：WSL 侧就是这么用的。
    src = root / "src"
    if str(src) not in sys.path:
        sys.path.insert(0, str(src))
    raw_db = args.db or str(root / ".data" / "restate-smoke.db")
    if not raw_db.startswith("sqlite:///"):
        target = Path(raw_db)
        target.parent.mkdir(parents=True, exist_ok=True)
        db_path = f"sqlite:///{target.as_posix()}"
    else:
        db_path = raw_db
    # 必须在导入 app 之前设置，build_deps 会读 Config.from_env()。
    os.environ["ARV2_DATABASE_URL"] = db_path

    import uvicorn

    from agent_runtime_v2.runtime.restate_app import app

    if app is None:  # pragma: no cover - 未安装 restate 时
        print("错误：未安装 restate-sdk，无法托管 endpoint（pip install -e '.[restate]'）")
        return 2

    print(f"== Restate endpoint 启动：http://{args.host}:{args.port}（审计库 {db_path}）==")
    uvicorn.run(app, host=args.host, port=args.port, log_level=args.log_level)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

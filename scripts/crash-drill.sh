#!/usr/bin/env bash
# 崩溃演练：进程在副作用写库后崩溃，恢复后不重复产生副作用。
# 用法：bash scripts/crash-drill.sh
set -euo pipefail
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$root"
python="$root/.venv/bin/python"
if [ ! -x "$python" ]; then
  echo "找不到 $python，请先运行 bash scripts/bootstrap.sh" >&2
  exit 1
fi
if curl -fsS --max-time 2 http://localhost:9070/health >/dev/null 2>&1; then
  echo "  [ok] restate admin 健康"
else
  echo "  [!] restate 未运行（本地演练不需要）"
fi
exec "$python" -m pytest tests/test_runtime.py -o addopts="" -q -k real_process_crash

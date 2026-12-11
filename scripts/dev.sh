#!/usr/bin/env bash
# 开发检查：静态检查 + 全量测试（Linux / macOS / WSL）。
#
# 用法：
#   bash scripts/dev.sh
#   bash scripts/dev.sh --no-install   # 只跑检查，不装依赖
set -euo pipefail
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$root"
python="$root/.venv/bin/python"
if [ ! -x "$python" ]; then
  echo "找不到 $python，请先运行 bash scripts/bootstrap.sh" >&2
  exit 1
fi
if [ "${1:-}" != "--no-install" ]; then
  "$python" -m pip install -e ".[dev]" --quiet
fi
echo "== 静态检查 =="
"$python" -m ruff check src tests scripts
echo "== 全量测试 =="
exec "$python" -m pytest -o addopts="" -q

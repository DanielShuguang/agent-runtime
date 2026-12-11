#!/usr/bin/env bash
# 一键初始化：建 venv、装依赖、生成 .env 与 .data、打印环境检查。
# 适用于 Linux / macOS / WSL；Windows 用 scripts/bootstrap.ps1。
#
# 用法：bash scripts/bootstrap.sh
set -euo pipefail
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$root"

PYTHON="${PYTHON:-python3}"
if [ ! -d .venv ]; then
  echo "== 创建 .venv =="
  "$PYTHON" -m venv .venv
fi
python="$root/.venv/bin/python"
echo "== 安装项目与开发依赖 =="
"$python" -m pip install --upgrade pip --quiet
"$python" -m pip install -e ".[dev]" --quiet
echo "== 生成本地配置 =="
"$python" -m agent_runtime.cli init
echo "== 环境检查 =="
"$python" -m agent_runtime.cli doctor --check-restate || true
echo
echo "完成。激活虚拟环境：source .venv/bin/activate"

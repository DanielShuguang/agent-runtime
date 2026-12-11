#!/usr/bin/env bash
# 真实 Restate 演练的小工具（在 WSL 里运行，避免 Windows↔WSL 的引号/路径问题）。
#
# 用法：
#   bash scripts/restate_wsl.sh status
#   bash scripts/restate_wsl.sh register
#   bash scripts/restate_wsl.sh run <run_id> [task]
#   bash scripts/restate_wsl.sh approve <run_id> <step_id> [approved|rejected]
#   bash scripts/restate_wsl.sh inspect <run_id>
#   bash scripts/restate_wsl.sh verify <run_id>
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
AUDIT="/root/restate/audit.db"
ADMIN="http://127.0.0.1:9070"
INGRESS="http://127.0.0.1:8080"
EP="http://127.0.0.1:9080"
PY=/root/agent-runtime-venv/bin/python

cli() {
  ( cd "$ROOT" && PYTHONPATH="$ROOT/src" "$PY" -X utf8 -m agent_runtime.cli "$@" --db "$AUDIT" )
}

cmd="${1:-status}"
shift || true

case "$cmd" in
  status)
    echo "server:   $(curl -sS -m 3 -o /dev/null -w '%{http_code}' "$ADMIN/health" || echo down)"
    echo "endpoint: $(curl -sS -m 3 -o /dev/null -w '%{http_code}' "$EP/health" || echo down)"
    ;;
  register)
    # Restate 1.8 默认用 HTTP/2 发现；uvicorn 只有 HTTP/1.1，故显式声明 use_http_11。
    curl -sS -m 20 -X POST "$ADMIN/deployments" -H 'content-type: application/json' \
      -d "{\"uri\":\"$EP\",\"use_http_11\":true}"
    echo
    ;;
  run)
    run_id="$1"
    task="${2:-查资料并总结}"
    # 工作流是同步调用：脚本规划器会真实访问网络，给足 2 分钟。
    curl -sS -m 120 -X POST "$INGRESS/AgentRun/$run_id/run" -H 'content-type: application/json' \
      -d "{\"run_id\":\"$run_id\",\"task\":\"$task\"}"
    echo
    ;;
  approve)
    run_id="$1"; step_id="$2"; decision="${3:-approved}"
    curl -sS -m 20 -X POST "$INGRESS/AgentRun/$run_id/approve" -H 'content-type: application/json' \
      -d "{\"step_id\":\"$step_id\",\"decision\":\"$decision\",\"by\":\"wsl-smoke\",\"note\":\"真实服务端演练\"}"
    echo
    ;;
  inspect)
    cli inspect "$1" --events
    ;;
  verify)
    cli verify "$1"
    ;;
  *)
    echo "未知子命令：$cmd" >&2
    exit 2
    ;;
esac

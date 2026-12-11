#!/usr/bin/env bash
# 真实 Restate 长任务中途崩溃演练：
#   发起慢工具长任务 → 在指定秒数后 kill -9 endpoint → 重新拉起 →
#   由 Restate 从 journal 重放剩余步骤 → 校验完成、链完整。
#
# 用法：scripts/restate_long_crash.sh [run_id] [minutes] [steps] [kill_after_seconds]
# 要求 endpoint 已用 ARV_RESTATE_SLOW_SECONDS/ARV_RESTATE_SLOW_STEPS 启动，
# 且时间足以覆盖整个长任务。
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
AUDIT="/root/restate/audit.db"
INGRESS="http://127.0.0.1:8080"
EP="http://127.0.0.1:9080"
PY=/root/agent-runtime-venv/bin/python
RUN_ID="${1:-run_long_crash}"
MINUTES="${2:-30}"
STEPS="${3:-6}"
KILL_AFTER="${4:-600}"
LOG="$ROOT/docs/reports/restate-long-crash.log"
SLOW_SECONDS="${SLOW_SECONDS:-300}"

cli() {
  ( cd "$ROOT" && PYTHONPATH="$ROOT/src" "$PY" -X utf8 -m agent_runtime.cli "$@" --db "$AUDIT" )
}

start_endpoint() {
  ( cd "$ROOT" && ARV_DATABASE_URL="sqlite:///$AUDIT" \
      ARV_RESTATE_SLOW_SECONDS="$SLOW_SECONDS" ARV_RESTATE_SLOW_STEPS="$STEPS" \
      setsid nohup "$PY" -X utf8 scripts/restate_serve.py --host 127.0.0.1 --port 9080 \
      --db "$AUDIT" --log-level warning >> /root/restate/endpoint.log 2>&1 < /dev/null & )
}

wait_endpoint() {
  local i
  for i in $(seq 1 60); do
    curl -sS -m 2 -o /dev/null -X POST -H 'content-type: application/json' \
      -d '{}' "$EP/discover" 2>/dev/null && return 0
    sleep 1
  done
  return 1
}

{
  echo "== 长任务崩溃演练开始 $(date -Is) run_id=$RUN_ID minutes=$MINUTES steps=$STEPS kill_after=${KILL_AFTER}s =="
  start_ts=$(date +%s)
  curl -sS -m 7200 -X POST "$INGRESS/AgentRun/$RUN_ID/run" \
    -H 'content-type: application/json' \
    -d "{\"run_id\":\"$RUN_ID\",\"task\":\"长任务崩溃演练（${STEPS} 段慢工具）\"}" \
    > /root/restate/long-crash-${RUN_ID}.json &
  CURL_PID=$!

  sleep "$KILL_AFTER"
  echo "$(date -Is) kill -9 endpoint（elapsed=$(( $(date +%s) - start_ts ))s）"
  pkill -9 -f restate_serve.py || true
  sleep 3
  echo "$(date -Is) 重启 endpoint"
  start_endpoint
  wait_endpoint || { echo "endpoint 重启失败"; exit 1; }

  while kill -0 "$CURL_PID" 2>/dev/null; do
    sleep 60
    line=$(cli inspect "$RUN_ID" 2>/dev/null | "$PY" -c 'import json,sys; d=json.load(sys.stdin); s=d.get("steps") or {}; done=sum(1 for v in s.values() if v.get("status")=="done"); print("status=%s events=%s done=%s" % (d.get("status"), d.get("event_count"), done))')
    echo "$(date -Is) ${line:-（尚无审计记录）} elapsed=$(( $(date +%s) - start_ts ))s"
  done
  wait "$CURL_PID" || true

  echo "== run 响应 =="
  cat /root/restate/long-crash-${RUN_ID}.json 2>/dev/null; echo
  echo "== inspect =="
  cli inspect "$RUN_ID" || true
  echo "== verify =="
  cli verify "$RUN_ID" || true
  echo "== 结束 $(date -Is) elapsed=$(( $(date +%s) - start_ts ))s =="
  echo "$RUN_ID" > /root/restate/last-long-crash-run
} 2>&1 | tee "$LOG"

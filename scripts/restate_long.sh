#!/usr/bin/env bash
# 真实 Restate 30 分钟长任务演练：发起调用，每分钟打印一次进度，
# 完成后校验审计链。endpoint 必须已用 ARV_RESTATE_SLOW_SECONDS 启动。
#
# 用法：scripts/restate_long.sh [run_id] [minutes] [steps]
# 日志：docs/reports/restate-long-30min.log
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
AUDIT="/root/restate/audit.db"
INGRESS="http://127.0.0.1:8080"
EP="http://127.0.0.1:9080"
PY=/root/agent-runtime-venv/bin/python
RUN_ID="${1:-run_long_30min}"
MINUTES="${2:-30}"
STEPS="${3:-6}"
LOG="$ROOT/docs/reports/restate-long-30min.log"
POLL="${POLL_SECONDS:-60}"

cli() {
  ( cd "$ROOT" && PYTHONPATH="$ROOT/src" "$PY" -X utf8 -m agent_runtime.cli "$@" --db "$AUDIT" )
}

# 提取 JSON 的状态 / 事件数 / 已完成步数
summarize() {
  "$PY" -c 'import json,sys; d=json.load(sys.stdin); s=d.get("steps") or {}; done=sum(1 for v in s.values() if v.get("status")=="done"); print("status=%s events=%s done=%s" % (d.get("status"), d.get("event_count"), done))'
}

{
  echo "== 长任务开始 $(date -Is) run_id=$RUN_ID minutes=$MINUTES steps=$STEPS =="
  before_ts=$(date +%s)
  curl -sS -m 7200 -X POST "$INGRESS/AgentRun/$RUN_ID/run" \
    -H 'content-type: application/json' \
    -d "{\"run_id\":\"$RUN_ID\",\"task\":\"30 分钟长任务演练（${STEPS} 段慢工具）\"}" \
    > /root/restate/long-${RUN_ID}.json &
  CURL_PID=$!

  while kill -0 "$CURL_PID" 2>/dev/null; do
    sleep "$POLL"
    line=$(cli inspect "$RUN_ID" 2>/dev/null | summarize)
    echo "$(date -Is) ${line:-（尚无审计记录）} elapsed=$(( $(date +%s) - before_ts ))s"
  done
  wait "$CURL_PID" || true

  echo "== run 响应 =="
  cat /root/restate/long-${RUN_ID}.json 2>/dev/null; echo
  echo "== inspect =="
  cli inspect "$RUN_ID" || true
  echo "== verify =="
  cli verify "$RUN_ID" || true
  echo "== 结束 $(date -Is) elapsed=$(( $(date +%s) - before_ts ))s =="
} 2>&1 | tee "$LOG"

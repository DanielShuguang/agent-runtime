#!/usr/bin/env bash
# 真实 Restate 崩溃演练：
#   1. 发起一个工作流调用（后台 curl）；
#   2. 在工具执行中途 kill -9 endpoint 进程（模拟 worker 崩溃）；
#   3. 重新拉起 endpoint，等 Restate 从 journal 重放并完成任务；
#   4. 校验审计链、状态、以及 outbox 邮件数量没有重复。
#
# 结果：/root/restate/crash-<run_id>.json 保存最初的调用响应；
#       /root/restate/last-crash-run 保存 run_id，供后续检查。
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
AUDIT="/root/restate/audit.db"
INGRESS="http://127.0.0.1:8080"
EP="http://127.0.0.1:9080"
PY=/root/agent-runtime-venv/bin/python
RUN_ID="run_crash_$(date +%s)"
TASK="Restate 崩溃恢复演练：介绍 durable execution"
OUTBOX="$ROOT/.data/outbox"

start_endpoint() {
  ( cd "$ROOT" && ARV_DATABASE_URL="sqlite:///$AUDIT" setsid nohup \
      "$PY" -X utf8 scripts/restate_serve.py --host 127.0.0.1 --port 9080 \
      --db "$AUDIT" --log-level warning >> /root/restate/endpoint.log 2>&1 < /dev/null & )
}

wait_endpoint() {
  local i
  for i in $(seq 1 60); do
    if curl -sS -m 2 -o /dev/null -X POST -H 'content-type: application/json' \
        -d '{}' "$EP/discover" 2>/dev/null; then
      return 0
    fi
    sleep 1
  done
  return 1
}

cli() {
  ( cd "$ROOT" && PYTHONPATH="$ROOT/src" "$PY" -X utf8 -m agent_runtime.cli "$@" --db "$AUDIT" )
}

before=$(ls "$OUTBOX" 2>/dev/null | wc -l)
echo "run_id=$RUN_ID  outbox_before=$before"

curl -sS -m 300 -X POST "$INGRESS/AgentRun/$RUN_ID/run" \
  -H 'content-type: application/json' \
  -d "{\"run_id\":\"$RUN_ID\",\"task\":\"$TASK\"}" \
  > "/root/restate/crash-$RUN_ID.json" &
CURL_PID=$!

sleep 3
echo "kill -9 endpoint ..."
pkill -9 -f restate_serve.py || true
sleep 2
echo "restart endpoint ..."
start_endpoint
wait_endpoint || { echo "endpoint 重启失败"; exit 1; }
echo "endpoint 已恢复，等待 Restate 重放 ..."

if ! wait "$CURL_PID"; then
  echo "调用 curl 失败（可能超时）"
fi
cat "/root/restate/crash-$RUN_ID.json" 2>/dev/null
echo

for i in $(seq 1 120); do
  if cli inspect "$RUN_ID" 2>/dev/null | grep -q '"status": "completed"'; then
    break
  fi
  sleep 1
done

echo "== 最终状态 =="
cli inspect "$RUN_ID" || true
cli verify "$RUN_ID" || true
after=$(ls "$OUTBOX" 2>/dev/null | wc -l)
echo "outbox_before=$before outbox_after=$after 新增=$((after - before))"
echo "$RUN_ID" > /root/restate/last-crash-run
echo "run_id=$RUN_ID 已记录"

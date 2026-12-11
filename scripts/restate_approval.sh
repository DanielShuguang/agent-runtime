#!/usr/bin/env bash
# 真实 Restate 审批路径演练（需要 endpoint 以 ARV_RESTATE_APPROVAL=1 启动）：
#   1. 后台发起 run（s4 会等待 approval promise，HTTP 调用保持挂起）；
#   2. 读审计库确认 waiting_approval；
#   3. 调 approve shared handler；
#   4. 确认 run 完成、审计链完整、send_email 只执行一次。
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
AUDIT="/root/restate/audit.db"
INGRESS="${INGRESS:-http://127.0.0.1:8080}"
EP="${EP:-http://127.0.0.1:9080}"
RUN_ID="${1:-run_approval_$(date +%s)}"
TASK="${2:-审批路径实测：Restate shared handler 解析 durable promise}"
DECISION="${3:-approved}"

json_escape() { printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g'; }
run_body=$(printf '{"run_id":"%s","task":"%s"}' "$RUN_ID" "$(json_escape "$TASK")")

echo "run_id=$RUN_ID"
curl -sS -m 300 -X POST "$INGRESS/AgentRun/$RUN_ID/run" \
  -H 'content-type: application/json' -d "$run_body" \
  > "/root/restate/approval-$RUN_ID.json" 2>&1 &
CURL_PID=$!

pending=""
for _ in $(seq 1 60); do
  out=$( ( cd "$ROOT" && PYTHONPATH="$ROOT/src" /root/agent-runtime-venv/bin/python -X utf8 \
      -m agent_runtime.cli inspect "$RUN_ID" --db "$AUDIT" ) 2>/dev/null ) || true
  if printf '%s' "$out" | grep -q 'waiting_approval'; then
    pending="yes"
    break
  fi
  sleep 1
done
if [ -z "$pending" ]; then
  echo "没能观察到 waiting_approval"
fi

echo "== 审批前 =="
( cd "$ROOT" && PYTHONPATH="$ROOT/src" /root/agent-runtime-venv/bin/python -X utf8 \
    -m agent_runtime.cli inspect "$RUN_ID" --db "$AUDIT" ) || true

echo "== approve（$DECISION）=="
curl -sS -X POST "$INGRESS/AgentRun/$RUN_ID/approve" \
  -H 'content-type: application/json' \
  -d "{\"step_id\":\"s4\",\"decision\":\"$DECISION\",\"by\":\"alice\",\"note\":\"真实 Restate 审批演练\"}"
echo

wait "$CURL_PID" || true
echo "== run 响应 =="
cat "/root/restate/approval-$RUN_ID.json" 2>/dev/null
echo

for _ in $(seq 1 60); do
  if ( cd "$ROOT" && PYTHONPATH="$ROOT/src" /root/agent-runtime-venv/bin/python -X utf8 \
      -m agent_runtime.cli inspect "$RUN_ID" --db "$AUDIT" ) 2>/dev/null | grep -q '"status": "completed"'; then
    break
  fi
  sleep 1
done

echo "== 审批后 =="
( cd "$ROOT" && PYTHONPATH="$ROOT/src" /root/agent-runtime-venv/bin/python -X utf8 \
    -m agent_runtime.cli inspect "$RUN_ID" --db "$AUDIT" ) || true
( cd "$ROOT" && PYTHONPATH="$ROOT/src" /root/agent-runtime-venv/bin/python -X utf8 \
    -m agent_runtime.cli verify "$RUN_ID" --db "$AUDIT" ) || true
echo "$RUN_ID" > /root/restate/last-approval-run

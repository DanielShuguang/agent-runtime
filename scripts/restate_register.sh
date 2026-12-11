#!/usr/bin/env bash
# 注册 endpoint 到 Restate admin（uvicorn 只支持 HTTP/1.1，必须 use_http_11）。
set -uo pipefail
URI="${1:-http://127.0.0.1:9080}"
curl -sS -X POST http://127.0.0.1:9070/deployments \
  -H 'content-type: application/json' \
  -d "{\"uri\":\"$URI\",\"use_http_11\":true}" | head -c 400
echo

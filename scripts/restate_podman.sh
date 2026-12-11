#!/usr/bin/env bash
# 在 Linux / WSL 内用 Podman 运行 Restate 服务端。
#
# 用法：
#   bash scripts/restate_podman.sh build      # 用本地静态二进制构建镜像
#   bash scripts/restate_podman.sh start      # 启动容器（host 网络）
#   bash scripts/restate_podman.sh register   # 把 endpoint 注册到 Restate
#   bash scripts/restate_podman.sh status     # 查看容器与健康状态
#   bash scripts/restate_podman.sh logs       # 查看日志
#   bash scripts/restate_podman.sh stop       # 停止并删除容器
#
# 需要：podman（Linux/WSL）；Restate 静态二进制（默认 /root/restate/...）。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
IMAGE="${ARV_RESTATE_IMAGE:-localhost/restate:1.8.1}"
NAME="${ARV_RESTATE_CONTAINER:-restate}"
BINARY="${ARV_RESTATE_BINARY:-/root/restate/restate-server-x86_64-unknown-linux-musl/restate-server}"
DATA_DIR="${ARV_RESTATE_DATA:-/root/restate/podman-data}"
ADMIN="${ARV_RESTATE_ADMIN:-http://127.0.0.1:9070}"
ENDPOINT="${ARV_RESTATE_ENDPOINT:-http://127.0.0.1:9080}"

build() {
  if [[ ! -f "$BINARY" ]]; then
    echo "找不到 Restate 二进制：$BINARY" >&2
    echo "可设置 ARV_RESTATE_BINARY，或先按 docs/06-environments.md 下载。" >&2
    exit 1
  fi
  local ctx
  ctx="$(mktemp -d)"
  trap 'rm -rf "$ctx"' EXIT
  cp "$BINARY" "$ctx/restate-server"
  cp /etc/ssl/certs/ca-certificates.crt "$ctx/ca-certificates.crt"
  podman build -t "$IMAGE" -f "$ROOT/deploy/restate/Containerfile.local" "$ctx"
}

start() {
  mkdir -p "$DATA_DIR"
  podman rm -f "$NAME" >/dev/null 2>&1 || true
  podman run -d --name "$NAME" --restart=unless-stopped --network host \
    -v "$DATA_DIR:/data" "$IMAGE" --base-dir /data --no-logo >/dev/null
  echo "已启动容器 $NAME（镜像 $IMAGE，数据目录 $DATA_DIR）"
}

register() {
  curl -sS -X POST "$ADMIN/deployments" \
    -H 'content-type: application/json' \
    -d "{\"uri\":\"$ENDPOINT\",\"use_http_11\":true}"
  echo
}

status() {
  podman ps --filter "name=$NAME" --format '{{.Names}} {{.Status}} {{.Image}}'
  curl -s -o /dev/null -w "admin health=%{http_code}\n" "$ADMIN/health" || true
}

case "${1:-status}" in
  build) build ;;
  start) start ;;
  register) register ;;
  status) status ;;
  logs) podman logs --tail 50 "$NAME" ;;
  stop) podman rm -f "$NAME" ;;
  *) echo "用法：$0 {build|start|register|status|logs|stop}" >&2; exit 2 ;;
esac

# Podman 运行 Restate 实测记录

日期：2026-12-11  
环境：Windows 11 + WSL2 Ubuntu 24.04，Podman 4.9.3（WSL 内），restate-server 1.8.1（musl 静态）  
目的：验证 Restate 服务端以 Podman 容器运行，端到端执行一次真实 run。

## 步骤

```bash
# 1. WSL 内安装 Podman
sudo apt install -y podman

# 2. 用本地静态二进制构建镜像（避免从 quay.io 拉基础镜像）
bash scripts/restate_podman.sh build

# 3. 启动容器（host 网络，容器内 8080/9070/5122 直接监听 WSL）
bash scripts/restate_podman.sh start

# 4. 启动 endpoint（WSL，另一个终端）
ARV_RESTATE_APPROVAL=0 /root/arv2-venv/bin/python scripts/restate_serve.py \
  --host 0.0.0.0 --port 9080 --db /root/restate/audit-podman.db

# 5. 注册 deployment（Restate 1.8 需要 use_http_11）
bash scripts/restate_podman.sh register
```

## 结果

- 容器：`restate Up`，重启策略 `unless-stopped`；`GET /health` 返回 200。
- deployment：`dp_15hl6wPWRSwMazY7eJRNdnj`，`http_version=HTTP/1.1`，`sdk_version=restate-sdk-python/1.6.0`。
- `run_podman_1`（从 WSL 发起）：completed，5/5 步，4 次工具调用，17 条审计事件。
- `run_podman_2`（从 Windows 经 `localhost:8080` 发起）：completed，5/5 步，17 条事件。
- `agent-runtime verify run_podman_1`：链完整（共 17 条事件）。

## 注意事项

- Windows 侧用 `http://localhost:9070` / `localhost:8080` 访问；WSL 端口转发只监听
  IPv6 回环，`127.0.0.1` 可能被拒绝。
- 官方镜像 `docker.restate.dev/restatedev/restate:1.8.1` 在 Windows Podman machine
  初始化时从 quay.io 下载镜像层曾长时间停滞；本地构建镜像可绕开该问题。
- 容器使用 `--network host` 时仅适用于 Linux/WSL；Podman Desktop 的 Windows 虚拟机
  需要改用端口映射，且 endpoint 需与容器在同一侧。

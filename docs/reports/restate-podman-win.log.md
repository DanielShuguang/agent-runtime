# Windows Podman 运行记录（2026-12-11）

环境：Windows 11、Podman 6.2.1、WSL 3.0.5、machine `podman-machine-default`（Fedora 45）。

## 布置

- 同一个 pod `arv` 内运行官方 Restate 1.8.1 镜像与本项目 endpoint 镜像；
- endpoint 镜像由 `deploy/restate/Containerfile.endpoint` 构建（python:3.12-slim + `pip install -e ".[restate]"`）；
- pod 端口：8080（ingress）、9070（admin）、5122（node）；endpoint 仅在 pod 内监听 9080。

## 验证

```text
curl http://localhost:9070/health              -> 200
POST /deployments (use_http_11:true)           -> dp_17MhmqrPxa57gUyae5eCBAB
POST /AgentRun/run_winpodman_2/run             -> completed，5/5 步，4 次工具调用，17 条事件
podman exec arv-endpoint ... verify            -> 链完整（共 17 条事件）
```

注意：默认 advertised address 会选 IPv6 链路本地地址，必须设置
`RESTATE_ADVERTISED_HOST=127.0.0.1`；machine 重启后需要 `podman pod start arv`，
`scripts/restate_podman_win.ps1 up` 已包含该步骤。

# 06 · 本机环境与 Windows 限制

> 2026-12-10 实测。换机器或升级后请更新本文件。

## 事实

| 项 | 状态 | 备注 |
|---|---|---|
| OS | Windows 11 | — |
| Shell | PowerShell 7.7.1 | 本 harness 的 `bash` 工具实际执行 PowerShell，见下方"坑" |
| Python | 3.14.7（`py` 启动器） | pip 26.2.1 |
| WSL | **有**，发行版 Ubuntu（`wsl -l -q`） | 默认发行版可用 |
| Docker | **未安装** | 备选路径 |
| 网络 | pypi / github 直连 200 | 可下载 release |
| Restate 服务端 | 未安装 | 官方只发 darwin / linux-musl，**无 Windows 二进制** |
| Restate 版本 | 最新 v1.8.1（2026-10-21） | 资产：`restate-server-x86_64-unknown-linux-musl.tar.xz` |

## 推荐路径：服务端跑 WSL，SDK 跑 Windows

WSL2 有 localhost 转发，Windows 侧进程可以直接连 `localhost`。

```powershell
# 1) 在 WSL 里装 （一次性）
wsl -d Ubuntu -- bash -lc "mkdir -p ~/restate && cd ~/restate && curl -LO https://github.com/restatedev/restate/releases/latest/download/restate-server-x86_64-unknown-linux-musl.tar.xz && tar xf restate-server-*.tar.xz && ./restate-server --version"

# 2) 起服务（后台）
wsl -d Ubuntu -- bash -lc "cd ~/restate && nohup ./restate-server > restate.log 2>&1 &"

# 3) Windows 侧验证
curl.exe -s http://localhost:9070/health
```

端口：`8080` 入口（ingress）、`9070` 管理 API、`5122` 节点通信。

## 备选路径

- **Docker**：`docker run -p 8080:8080 -p 9070:9070 docker.io/restatedev/restate:latest`
- **纯 Windows 回退**：`docs/07-decisions.md` 的 B 方案——保留 v1 的自研 journal，
  只抄 Restate 的设计（v1 的 1672 行已经能跑，代价是恢复逻辑要自己维护）。
- **远程**：任何一台 Linux 机器 / 云主机，改 `RESTATE_URL` 即可。

## 已知坑

1. **`bash` 工具不是 bash**：本会话里执行 `mkdir -p /e/workspace/x` 会在 `E:\e\workspace\x` 建目录。
   一律使用 `pwsh` 工具 + Windows 路径，或 `wsl --` 显式进入 Linux 环境。
2. **Python 3.14 兼容性**：Restate Python SDK 与部分依赖可能要求 3.10–3.13。
   S1 第一步就验证；不行就 `py -3.12 -m venv .venv`（需确认本机装了 3.12）。
3. **UTF-8**：Windows 控制台默认代码页会让中文乱码，跑脚本时用 `py -X utf8`。
4. **路径长度**：项目路径已较深，`.venv` 里的嵌套路径可能触发 260 字符限制；
   如报错，把 venv 建到 `C:\venvs\arv2` 再激活。
5. **防火墙**：WSL 的服务默认只监听 localhost，Windows 侧访问没有问题；
   若要从别的机器访问需要 WSL 端口代理（本项目不需要）。

## 冒烟 checklist（S1 验收用）

- [ ] `curl.exe -s http://localhost:9070/health` 返回 healthy
- [ ] Python 侧能 `import restate`（或选定版本后能装）
- [ ] 注册一个 hello 服务，调用两次、服务端日志只出现一次业务执行
- [ ] `kill -9` worker 后重启，同一调用不重复执行（日志里有 replay 迹象）

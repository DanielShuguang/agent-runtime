# 06 · 多系统环境：安装、启动与排查

> 目标：同一份代码在 Windows、Linux、macOS、WSL2 上都能用同一条命令启动；
> 差异只出现在“怎么建虚拟环境”和“Restate 跑在哪”，不出现在业务代码里。

## 支持矩阵

| 环境 | 状态 | 启动方式 | 备注 |
|---|---|---|---|
| Windows 10/11 + PowerShell | 已验证 | `pwsh scripts/bootstrap.ps1` | 建议 Python 3.12+ |
| Linux（x86_64） | 已验证 | `bash scripts/bootstrap.sh` | 本机 CI 同款 |
| macOS（Intel/Apple Silicon） | 理论可用 | `bash scripts/bootstrap.sh` | 未在真机验证；无平台相关代码 |
| WSL2（Ubuntu） | 已验证 | `bash scripts/bootstrap.sh` | Restate 服务端首选 |
| 纯标准库运行 | 已验证 | `PYTHONPATH=src python -m agent_runtime.cli` | 不建 venv 也能用 |

## 一、Windows

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
agent-runtime init
agent-runtime doctor --check-restate
agent-runtime useradd --name 演示用户 --role operator --db .data\demo.db `
    --users-file .data\users.json
agent-runtime run "Python 官方教程 入门" --token <token> `
    --db .data\demo.db --users-file .data\users.json
```

注意：

- 控制台默认 GBK，中文输出可能花屏；统一加 `-X utf8` 或设置
  `$env:PYTHONUTF8="1"`。脚本内部已尽量使用 UTF-8。
- 路径过长会触发 `WinError 206`；项目放在浅目录（如 `E:\src\agent-runtime`）。
- PowerShell 执行策略阻止脚本时：
  `Set-ExecutionPolicy -Scope Process Bypass`。
- 杀毒软件可能短暂锁住 `.data\*.db`；报 `database is locked` 时先停进程再重试。

## 二、Linux / macOS

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[dev]"
agent-runtime init
agent-runtime doctor
agent-runtime useradd --name 演示用户 --role operator --db .data/demo.db \
    --users-file .data/users.json
agent-runtime run "Python 官方教程 入门" --token <token> \
    --db .data/demo.db --users-file .data/users.json
```

macOS 自带 Python 可能低于 3.11，建议 `brew install python@3.12`。Apple Silicon
上所有依赖都是纯 Python（可选依赖 restate-sdk 也是），无需编译。

## 三、WSL2

1. 在 WSL 内安装 Python 与 venv：`sudo apt install python3 python3-venv python3-pip`；
2. 项目可以放在 `/mnt/e/...`，但 SQLite 并发写建议放 Linux 文件系统；
3. Windows 与 WSL 的 `localhost` 行为取决于 WSL 版本：新版本自动转发，旧版本需要
   `wsl hostname -I` 取 IP。跨系统互连不通时，把 endpoint 与 Restate 都放在同一侧。

Restate 服务端没有 Windows 原生二进制，Windows 用户有三种选择：

- Windows 上用 Podman machine 跑 Restate 容器（已验证，见下方 D 节，推荐）；
- WSL 内跑 `restate-server` 原生二进制；
- 或 Docker Desktop + `deploy/restate/docker-compose.yml`。

## 四、Restate 的三种启动方式

**A. 原生二进制（Linux/WSL）**

```bash
curl -LO https://github.com/restatedev/restate/releases/download/v1.8.1/restate-server-x86_64-unknown-linux-musl.tar.xz
tar -xf restate-server-x86_64-unknown-linux-musl.tar.xz
./restate-server-x86_64-unknown-linux-musl/restate-server --base-dir ./restate-data --no-logo
```

**B. Docker（任意系统）**

```bash
docker compose -f deploy/restate/docker-compose.yml up -d
```

镜像与端口见 compose 文件；本机未安装 Docker，未做实测，按官方镜像标签使用。

**D. Podman（Windows，已验证）**

Windows 上的 Podman 由 WSL2 虚拟机托管（`podman-machine-default`；实测 Podman 6.2.1 +
WSL 3.0.5），但命令与容器都在 Windows 侧执行，**不需要** Ubuntu 里的 Podman。
Restate 与 endpoint 放在同一个 pod 里，共享网络命名空间，这样容器回连 endpoint
不经过 Windows 防火墙：

```powershell
# 一键：启动 machine、构建 endpoint 镜像、创建并启动 pod
.\scripts\restate_podman_win.ps1 up

# 注册（Restate 1.8 需要 use_http_11；只需一次，数据卷会保留）
.\scripts\restate_podman_win.ps1 register

# 运行一次
curl.exe -X POST http://localhost:8080/AgentRun/run_podman_2/run ^
  -H "content-type: application/json" ^
  -d "{\"run_id\":\"run_podman_2\",\"task\":\"Python 官方教程 入门\",\"user_id\":\"alice\",\"org_id\":\"default\"}"

# 状态 / 日志 / 停止
.\scripts\restate_podman_win.ps1 status
.\scripts\restate_podman_win.ps1 logs
.\scripts\restate_podman_win.ps1 down
```

- pod `arv` 内含 `restate`（8080 ingress、9070 admin、5122 node）与 `arv-endpoint`
  （9080，uvicorn）；endpoint 镜像由 `deploy/restate/Containerfile.endpoint` 构建，
  基础镜像 `python:3.12-slim`，安装 `.[restate]`（extra 已包含 uvicorn）；
- 审计库在命名卷 `arv-audit` 的 `/data/audit.db`，Restate 数据在 `arv-restate`，
  重启 machine 不丢；
- 必须设置 `RESTATE_ADVERTISED_HOST=127.0.0.1`：默认会通告 IPv6 链路本地地址，
  节点自连失败并报 `Failed to auto provision the cluster`；
- machine 重启后容器不会自动恢复，`up` 会重新 `podman pod start arv`；
- Windows 防火墙默认对 python.exe 有 Inbound Block，所以不要把 endpoint 放在宿主机
  再让容器回连；同 pod 是已验证的解法；
- Linux/WSL 仍可使用 `scripts/restate_podman.sh` + `--network host`（见脚本注释）。

**Windows Podman 上的长任务演练**

要验证 Restate 的 30 分钟级“慢工具 + 崩溃恢复”，需要让 endpoint 用慢速规划器启动：

```powershell
$podman = "C:\Users\<你>\AppData\Local\Programs\Podman\podman.exe"

# 1. 用最新代码构建镜像（构建上下文只需 pyproject/README/LICENSE/src/scripts/restate_serve.py）
podman build -q -t arv-endpoint:long -f deploy\restate\Containerfile.endpoint .data\endpoint-image

# 2. 替换 endpoint（slow 环境只对这个容器生效；不要影响其他 run）
podman rm -f arv-endpoint
podman run -d --pod arv --name arv-endpoint `
  -e ARV_RESTATE_SLOW_SECONDS=1800 -e ARV_RESTATE_SLOW_STEPS=6 `
  -v arv-audit:/data arv-endpoint:long --db /data/audit.db

# 3. 重新注册（force + use_http_11）
curl.exe -X POST http://localhost:9070/deployments -H "content-type: application/json" `
  -d "{"uri":"http://127.0.0.1:9080","use_http_11":true,"force":true}"

# 4. 提交长任务并轮询
curl.exe -sS -m 7200 -X POST http://localhost:8080/AgentRun/run_win_long_30min/run `
  -H "content-type: application/json" `
  -d "{"run_id":"run_win_long_30min","task":"Windows Podman Restate 30 分钟长任务（6 段慢工具）"}"
podman exec arv-endpoint python -m agent_runtime.cli inspect run_win_long_30min --db /data/audit.db
podman exec arv-endpoint python -m agent_runtime.cli verify run_win_long_30min --db /data/audit.db
```

- `ARV_RESTATE_SLOW_SECONDS` 是**每一步**的秒数，不是总时长；30 分钟用 `300 × 6`；
- 单步超过 Restate 的 `abort_timeout`（默认 10 分钟）会被断开并无限重试，所以每步必须小于 10 分钟；
- 六段各 300 秒，总时长约 30 分钟；`inspect` 里 `s1..s6` 依次 `running → done`；
- 期间不要向该 endpoint 发其他 run，否则同样会等 30 分钟；
- 结束后把 curl 响应、inspect/verify 输出归档到 `docs/reports/restate-podman-long.log`。

**C. 不启动**

本地 durable 内核（`runtime/local.py`）不依赖 Restate，崩溃恢复、审批、审计都能跑；
只有需要“进程被杀后零恢复成本”时才启用 Restate。

注册 deployment（Restate 1.8 默认 HTTP/2，uvicorn 需要显式声明 HTTP/1.1）：

```bash
curl -X POST localhost:9070/deployments -H 'content-type: application/json' \
  -d '{"uri":"http://127.0.0.1:9080","use_http_11":true}'
```

## 五、环境变量与文件位置

| 文件/变量 | 默认 | 说明 |
|---|---|---|
| `.env` | 由 `agent-runtime init` 生成 | 已被 git 忽略 |
| `.env.example` | 仓库内 | 字段说明与样例 |
| `ARV_ENV_FILE` | 空 | 指定其他 `.env` 路径 |
| `ARV_DATABASE_URL` | `sqlite:///./.data/audit.db` | 相对路径按当前工作目录解析 |
| `ARV_SMTP_*` | 空 | 配置后走 SMTP，否则写 `.data/outbox` |
| `config/llm.toml` | 无 | 模型密钥；已被忽略 |

优先级：真实环境变量 > `.env` > 默认值。

## 六、故障排查

| 现象 | 原因 | 处理 |
|---|---|---|
| `ModuleNotFoundError: agent_runtime` | 未安装或不在项目根 | `pip install -e .`，或 `PYTHONPATH=src` |
| `database is locked` | 多进程同写或杀进程留下锁 | 停进程后重试；WSL 下别把库放 `/mnt/c` |
| `unable to open database file` | 目录不存在/无权限 | `agent-runtime init` 建 `.data`；检查路径 |
| 中文输出乱码 | Windows 控制台 GBK | `-X utf8` 或 `PYTHONUTF8=1` |
| `address already in use` | 旧的 endpoint 未退 | `pkill -f restate_serve.py`（WSL）或结束进程 |
| `[META0014] ... HTTP1.1` | 注册未声明 HTTP/1.1 | 注册体加 `"use_http_11": true` |
| `npx` 找不到 | 未装 Node.js | 只用内置工具可忽略；MCP 需要 Node |
| `PermissionError`（工具） | 角色白名单不含该工具 | 用 operator/admin，或 `useradd --extra-tool` |

## 七、CI 建议

- Linux 上跑 `bash scripts/dev.sh` 即可覆盖全部测试；
- Windows 上跑 `pwsh scripts/dev.ps1 -NoInstall`；
- 测试不依赖网络与真实模型；Restate/MCP 的真实服务端演练放在手动脚本里。

# 崩溃演练脚本（S3 完成后才有真实动作，当前只做前置检查）
#
# 目的：证明"杀进程后不重复产生副作用"。这是第 4 条需求唯一有说服力的证据。
#
# 用法：
#   pwsh scripts/crash-drill.ps1

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root ".venv\Scripts\python.exe"

Write-Host "== 前置检查 ==" -ForegroundColor Cyan

if (-not (Test-Path $python)) {
    Write-Host "  [x] 没有 .venv，先跑 scripts/dev.ps1" -ForegroundColor Yellow
    exit 1
}
Write-Host "  [ok] python: $python"

$wsl = (wsl -l -q 2>$null) -join ","
if ($wsl -match "Ubuntu") {
    Write-Host "  [ok] WSL 发行版: $wsl"
} else {
    Write-Host "  [!] 未检测到 WSL Ubuntu（Restate 服务端需要有），见 docs/06-env-windows.md" -ForegroundColor Yellow
}

# Restate 是否在跑（8080 = ingress, 9070 = admin）
try {
    $probe = Invoke-WebRequest -Uri "http://localhost:9070/health" -TimeoutSec 2 -UseBasicParsing
    Write-Host "  [ok] restate admin 健康: $($probe.StatusCode)"
} catch {
    Write-Host "  [!] restate 未运行（预期：M3 才装）" -ForegroundColor Yellow
}

Write-Host ""
Write-Host "== 演练（S3 之后启用）==" -ForegroundColor Cyan
Write-Host "  1. 提交任务，工具步带 4s 延迟"
Write-Host "  2. 在副作用发生后、结果落账前 kill -9 进程"
Write-Host "  3. 重启，观察：工具调用次数 = 1，副作用行数 = 1，审计里 intent 与 result 各一条、无重复"
Write-Host ""
Write-Host "当前骨架阶段：S0 已完成，请从 HANDOFF.md 的 S1 开始。" -ForegroundColor Green
exit 0

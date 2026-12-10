# 崩溃演练：证明"进程在副作用之后崩溃，恢复后不重复产生副作用"
#
# 这是第 4 条需求最直接的证据。脚本做三件事：
#   1. 检查 venv；
#   2. 跑真实子进程崩溃测试（子进程在邮件副作用写库后 os._exit，父进程恢复）；
#   3. 打印当前是否能连真实 Restate 服务端（连不上不影响本地演练）。
#
# 用法：
#   pwsh scripts/crash-drill.ps1

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
$python = Join-Path $root ".venv\Scripts\python.exe"

Write-Host "== 前置检查 ==" -ForegroundColor Cyan
if (-not (Test-Path $python)) {
    Write-Host "  [x] 没有 .venv，先跑 scripts/dev.ps1" -ForegroundColor Yellow
    exit 1
}
Write-Host "  [ok] python: $python"

try {
    $probe = Invoke-WebRequest -Uri "http://localhost:9070/health" -TimeoutSec 2 -UseBasicParsing
    Write-Host "  [ok] restate admin 健康: $($probe.StatusCode)"
} catch {
    Write-Host "  [!] restate 未运行（本地演练不需要；服务端演练见 docs/10 §7）" -ForegroundColor Yellow
}

Write-Host ""
Write-Host "== 本地进程崩溃演练 ==" -ForegroundColor Cyan
& $python -m pytest tests/test_runtime.py -o addopts="" -q `
    -k "real_process_crash"
$code = $LASTEXITCODE

Write-Host ""
if ($code -eq 0) {
    Write-Host "  [ok] 恢复后状态 completed、外部发信 0 次、s4 deduped=True" -ForegroundColor Green
    Write-Host "  详细断言见 tests/test_runtime.py::test_real_process_crash_does_not_duplicate_email"
} else {
    Write-Host "  [x] 崩溃演练失败，读上面的 pytest 输出" -ForegroundColor Red
}
exit $code

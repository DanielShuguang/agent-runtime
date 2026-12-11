# 一键初始化：建 venv、装依赖、生成 .env 与 .data、打印环境检查。
# 适用于 Windows PowerShell；Linux/macOS/WSL 用 scripts/bootstrap.sh。
#
# 用法：pwsh scripts/bootstrap.ps1
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

if (-not (Test-Path ".venv")) {
    Write-Host "== 创建 .venv ==" -ForegroundColor Cyan
    if (Get-Command py -ErrorAction SilentlyContinue) {
        py -m venv .venv
    } else {
        python -m venv .venv
    }
}
$python = Join-Path $root ".venv\Scripts\python.exe"
Write-Host "== 安装项目与开发依赖 ==" -ForegroundColor Cyan
& $python -m pip install --upgrade pip --quiet
& $python -m pip install -e ".[dev]" --quiet
Write-Host "== 生成本地配置 ==" -ForegroundColor Cyan
& $python -m agent_runtime.cli init
Write-Host "== 环境检查 ==" -ForegroundColor Cyan
& $python -m agent_runtime.cli doctor --check-restate
Write-Host "完成。激活虚拟环境：.venv\Scripts\Activate.ps1" -ForegroundColor Green

# 开发脚本：建 venv、装依赖、跑测试
#
# 用法（在项目根目录）：
#   pwsh scripts/dev.ps1
#   pwsh scripts/dev.ps1 -NoInstall     # 只跑测试

param(
    [switch]$NoInstall
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

if (-not (Test-Path ".venv")) {
    Write-Host "== 创建 venv ==" -ForegroundColor Cyan
    py -m venv .venv
}

$python = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path $python)) {
    Write-Error "找不到 $python"
    exit 1
}

if (-not $NoInstall) {
    Write-Host "== 安装依赖（pytest / mypy；无运行时依赖）==" -ForegroundColor Cyan
    & $python -m pip install --upgrade pip --quiet
    & $python -m pip install pytest mypy --quiet
    # Restate SDK 在 M3 才需要，这里不装，保证骨架在无网/无服务时也能测
}

Write-Host "== 跑测试 ==" -ForegroundColor Cyan
& $python -m pytest -q
exit $LASTEXITCODE

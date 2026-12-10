# 开发脚本：建 venv、装依赖、跑测试与静态检查
#
# 用法（在项目根目录）：
#   pwsh scripts/dev.ps1
#   pwsh scripts/dev.ps1 -NoInstall     # 只跑检查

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
    Write-Host "== 安装项目与开发依赖（pytest / ruff）==" -ForegroundColor Cyan
    & $python -m pip install --upgrade pip --quiet
    & $python -m pip install -e ".[dev]" --quiet
    # Restate SDK 是可选的：本地 durable 内核与全部默认测试都不需要它。
    # 要连真实 Restate 时再执行：
    #   $python -m pip install -e ".[restate]"
}

Write-Host "== 静态检查 ==" -ForegroundColor Cyan
& $python -m ruff check src tests scripts
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Write-Host "== 全量测试 ==" -ForegroundColor Cyan
# pyproject 的 addopts 里已有 -q，这里覆盖掉才能看到通过数汇总
& $python -m pytest -o addopts="" -q
exit $LASTEXITCODE

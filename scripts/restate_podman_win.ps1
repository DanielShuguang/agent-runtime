# 在 Windows Podman 中启动 Restate 与本项目 endpoint（同一 pod）。
# 用法：.\scripts\restate_podman_win.ps1 up|down|status|logs|register
[CmdletBinding()]
param(
    [ValidateSet("up", "down", "status", "logs", "register")]
    [string]$Action = "up"
)
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$podman = Join-Path $env:LOCALAPPDATA "Programs\Podman\podman.exe"
if (-not (Test-Path $podman)) {
    $cmd = Get-Command podman -ErrorAction SilentlyContinue
    if ($cmd) { $podman = $cmd.Source } else { throw "未找到 podman.exe，请先安装 Podman Desktop。" }
}
$podName = "arv"
$endpointImage = "arv-endpoint:latest"
$restateImage = "docker.restate.dev/restatedev/restate:1.8.1"
$auditVolume = "arv-audit"
$restateVolume = "arv-restate"

function Invoke-Podman {
    param([string[]]$Arguments)
    & $podman @Arguments
    if ($LASTEXITCODE -ne 0) { throw "podman $($Arguments -join ' ') 失败（退出码 $LASTEXITCODE）" }
}
function Test-Podman {
    param([string[]]$Arguments)
    & $podman @Arguments 2>$null | Out-Null
    return ($LASTEXITCODE -eq 0)
}
function Wait-Health {
    param([string]$Url, [int]$Seconds = 90)
    $deadline = (Get-Date).AddSeconds($Seconds)
    while ((Get-Date) -lt $deadline) {
        $code = curl.exe -s -o NUL -w "%{http_code}" -m 3 $Url 2>$null
        if ($code -eq "200") { return $true }
        Start-Sleep -Seconds 2
    }
    return $false
}
function Ensure-Machine {
    $names = @(& $podman machine list --format "{{.Name}}" 2>$null | Where-Object { $_ })
    if (-not $names) {
        Invoke-Podman @("machine", "init")
        Invoke-Podman @("machine", "start")
        return
    }
    $state = @(& $podman machine list --format "{{.Running}}" 2>$null)
    if ($state -contains "false") { Invoke-Podman @("machine", "start") }
}
function Build-EndpointImage {
    if (Test-Podman @("image", "exists", $endpointImage)) { return }
    Write-Host "构建 endpoint 镜像（首次约 1-2 分钟）..."
    $ctx = Join-Path $root ".data\endpoint-image"
    Remove-Item -Recurse -Force $ctx -ErrorAction SilentlyContinue
    New-Item -ItemType Directory -Force (Join-Path $ctx "src"), (Join-Path $ctx "scripts") | Out-Null
    Copy-Item (Join-Path $root "src\*") (Join-Path $ctx "src") -Recurse
    Copy-Item (Join-Path $root "pyproject.toml"), (Join-Path $root "README.md"), (Join-Path $root "LICENSE") $ctx
    Copy-Item (Join-Path $root "scripts\restate_serve.py") (Join-Path $ctx "scripts")
    Invoke-Podman @("build", "-q", "-t", $endpointImage, "-f", (Join-Path $root "deploy\restate\Containerfile.endpoint"), $ctx)
}
function Ensure-Pod {
    if (-not (Test-Podman @("pod", "exists", $podName))) {
        Invoke-Podman @("pod", "create", "--name", $podName, "-p", "8080:8080", "-p", "9070:9070", "-p", "5122:5122")
    }
    if (-not (Test-Podman @("volume", "exists", $auditVolume))) { Invoke-Podman @("volume", "create", $auditVolume) }
    if (-not (Test-Podman @("volume", "exists", $restateVolume))) { Invoke-Podman @("volume", "create", $restateVolume) }
    $names = @(& $podman ps -a --format "{{.Names}}" 2>$null)
    if (-not ($names -contains "arv-endpoint")) {
        Invoke-Podman @("run", "-d", "--pod", $podName, "--name", "arv-endpoint",
            "-v", "${auditVolume}:/data", $endpointImage, "--db", "/data/audit.db")
    }
    if (-not ($names -contains "restate")) {
        Invoke-Podman @("run", "-d", "--pod", $podName, "--name", "restate",
            "-e", "RESTATE_ADVERTISED_HOST=127.0.0.1", "-v", "${restateVolume}:/restate-data",
            $restateImage, "--no-logo")
    }
}

switch ($Action) {
    "up" {
        Ensure-Machine
        Build-EndpointImage
        Ensure-Pod
        Invoke-Podman @("pod", "start", $podName)
        if (-not (Wait-Health "http://localhost:9070/health")) { throw "Restate 90 秒内未就绪，请用 logs 查看。" }
        Write-Host ""
        Write-Host "服务已启动："
        Write-Host "  Restate ingress : http://localhost:8080"
        Write-Host "  Restate admin   : http://localhost:9070"
        Write-Host "  endpoint        : http://127.0.0.1:9080（pod 内地址）"
        Write-Host "  下一步          : .\scripts\restate_podman_win.ps1 register"
    }
    "register" {
        $body = '{"uri":"http://127.0.0.1:9080","use_http_11":true}'
        try {
            $result = Invoke-RestMethod -Method Post -Uri "http://localhost:9070/deployments" -ContentType "application/json" -Body $body
            $result | ConvertTo-Json -Compress
        } catch {
            Write-Host "注册失败（可能已注册过）：$($_.Exception.Message)"
        }
    }
    "status" {
        & $podman machine list
        & $podman pod ps
        & $podman ps --format "{{.Names}} {{.Status}}"
        $admin = curl.exe -s -o NUL -w "%{http_code}" -m 3 http://localhost:9070/health 2>$null
        Write-Host "Restate admin health = $admin"
    }
    "logs" {
        & $podman logs --tail 80 restate
        & $podman logs --tail 80 arv-endpoint
    }
    "down" {
        Invoke-Podman @("pod", "stop", $podName)
        Write-Host "pod $podName 已停止；数据保留在卷 $auditVolume / $restateVolume。"
    }
}

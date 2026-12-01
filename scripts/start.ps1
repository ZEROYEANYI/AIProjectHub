<#
.SYNOPSIS
  启动 ProjectHub 本地管理面板。

.DESCRIPTION
  检查 Python 环境与配置，初始化 SQLite 数据库，然后在前台启动 HTTP 服务。
  默认只监听 127.0.0.1:8765（端口可在 config/projects.json 中修改）。

.EXAMPLE
  powershell -NoProfile -ExecutionPolicy Bypass -File scripts\start.ps1

.EXAMPLE
  powershell -NoProfile -ExecutionPolicy Bypass -File scripts\start.ps1 -Port 8790
#>
param(
    [int]$Port = 0,
    [string]$BindHost = "",
    [switch]$NoBrowser
)

$ErrorActionPreference = "Stop"

$Root = Split-Path -Parent $PSScriptRoot
$ConfigPath = Join-Path $Root "config\projects.json"
$ServerPath = Join-Path $Root "src\server.py"

function Write-Step([string]$Message) {
    Write-Host "[ProjectHub] $Message" -ForegroundColor Cyan
}

function Stop-WithError([string]$Message, [int]$Code = 1) {
    Write-Host ""
    Write-Host "[ProjectHub] 启动失败：$Message" -ForegroundColor Red
    Write-Host "[ProjectHub] 详细日志：$(Join-Path $Root 'logs\server.log')" -ForegroundColor DarkGray
    exit $Code
}

if (-not (Test-Path -LiteralPath $ConfigPath)) {
    Stop-WithError "找不到配置文件 $ConfigPath" 2
}
if (-not (Test-Path -LiteralPath $ServerPath)) {
    Stop-WithError "找不到服务入口 $ServerPath" 2
}

# ---------- Python ----------
$Python = $null
$PythonArgs = @()
$candidates = @()
if ($env:PROJECTHUB_PYTHON) { $candidates += @(@{ Cmd = $env:PROJECTHUB_PYTHON; Pre = @() }) }
$candidates += @(@{ Cmd = "python"; Pre = @() }, @{ Cmd = "py"; Pre = @("-3") })

foreach ($candidate in $candidates) {
    try {
        $probe = & $candidate.Cmd @($candidate.Pre + @("-c", "import sys; print(sys.version.split()[0])")) 2>$null
        if ($LASTEXITCODE -eq 0 -and $probe) {
            & $candidate.Cmd @($candidate.Pre + @("-c", "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)"))
            if ($LASTEXITCODE -eq 0) {
                $Python = $candidate.Cmd
                $PythonArgs = $candidate.Pre
                Write-Step "Python：$probe（$Python）"
                break
            } else {
                Write-Host "[ProjectHub] 跳过 $($candidate.Cmd)：版本低于 3.10（$probe）" -ForegroundColor Yellow
            }
        }
    } catch {
        continue
    }
}
if (-not $Python) {
    Stop-WithError "未找到 Python 3.10+。请安装 Python，或设置环境变量 PROJECTHUB_PYTHON 指向 python.exe。" 2
}

# ---------- 配置与端口 ----------
try {
    $Config = Get-Content -LiteralPath $ConfigPath -Raw -Encoding UTF8 | ConvertFrom-Json
} catch {
    Stop-WithError "config\projects.json 不是合法 JSON：$($_.Exception.Message)" 2
}

$EffectiveHost = if ($BindHost) { $BindHost } else { [string]$Config.server.host }
$EffectivePort = if ($Port -gt 0) { $Port } else { [int]$Config.server.port }
if (-not $EffectiveHost) { $EffectiveHost = "127.0.0.1" }
if (-not $EffectivePort) { $EffectivePort = 8765 }

$AllowRemote = [bool]$Config.server.allow_remote
if ($EffectiveHost -notin @("127.0.0.1", "localhost", "::1") -and -not $AllowRemote) {
    Stop-WithError "host=$EffectiveHost 不是回环地址，且 config 中 allow_remote=false。如确需局域网访问，请显式改为 true。" 2
}

if ($EffectiveHost -in @("127.0.0.1", "localhost", "::1")) {
    try {
        $probeListener = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Loopback, $EffectivePort)
        $probeListener.Start()
        $probeListener.Stop()
    } catch {
        Stop-WithError "端口 $EffectivePort 已被占用。请停止占用进程，或用 -Port 换一个端口。" 3
    }
}

# ---------- 初始化数据库 ----------
Write-Step "初始化/检查数据库…"
Push-Location $Root
try {
    & $Python @($PythonArgs + @($ServerPath, "--init-only"))
    if ($LASTEXITCODE -ne 0) {
        Stop-WithError "数据库初始化失败（退出码 $LASTEXITCODE）" 4
    }
} finally {
    Pop-Location
}

# ---------- 启动 ----------
$Url = "http://127.0.0.1:$EffectivePort"
Write-Host ""
Write-Step "访问地址：$Url"
Write-Step "按 Ctrl+C 停止服务。"
Write-Host ""

if (-not $NoBrowser) {
    # 服务起得来再开浏览器，避免打开一个错误页
    Start-Job -ScriptBlock {
        param($TargetUrl)
        Start-Sleep -Seconds 2
        Start-Process $TargetUrl
    } -ArgumentList $Url | Out-Null
}

$ServerArgs = @($PythonArgs + @($ServerPath, "--port", "$EffectivePort"))
if ($BindHost) { $ServerArgs += @("--host", $BindHost) }

Push-Location $Root
try {
    & $Python @ServerArgs
    $exitCode = $LASTEXITCODE
} finally {
    Pop-Location
}

if ($exitCode -ne 0) {
    Write-Host ""
    Write-Host "[ProjectHub] 服务异常退出（退出码 $exitCode），请查看 logs\server.log。" -ForegroundColor Red
}
exit $exitCode

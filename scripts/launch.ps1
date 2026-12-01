#requires -Version 5.1
<#
.SYNOPSIS
  按需启动当前目录的 ProjectHub，并打开浏览器。供桌面快捷方式调用。
.DESCRIPTION
  先确认配置端口上的 /api/health 是否属于“当前目录”的实例：
  - 是：直接打开该实例。
  - 否：在后台启动当前目录的 src/server.py，等待就绪后再打开浏览器。
  如果配置端口被另一套 ProjectHub 占用，自动改用后面的空闲端口，
  并把实际端口写入 logs/instance.json；stop.ps1 只停当前目录的实例。
.EXAMPLE
  powershell -NoProfile -ExecutionPolicy Bypass -File scripts\launch.ps1
.EXAMPLE
  powershell -NoProfile -ExecutionPolicy Bypass -File scripts\launch.ps1 -NoBrowser
#>
param(
    [int]$Port = 0,
    [string]$BindHost = "",
    [switch]$NoBrowser
)

$ErrorActionPreference = "Stop"

$Root = Split-Path -Parent $PSScriptRoot
$ExpectedRoot = [System.IO.Path]::GetFullPath($Root).TrimEnd('\')
$ConfigPath = Join-Path $Root "config\projects.json"
$ServerPath = Join-Path $Root "src\server.py"
$LogDir = Join-Path $Root "logs"
$OutLog = Join-Path $LogDir "launcher.log"
$ErrLog = Join-Path $LogDir "launcher-error.log"
$RuntimePath = Join-Path $LogDir "instance.json"

function Show-Failure([string]$Message) {
    Write-Host "[ProjectHub] $Message" -ForegroundColor Red
    try {
        Add-Type -AssemblyName System.Windows.Forms -ErrorAction Stop
        [System.Windows.Forms.MessageBox]::Show(
            "$Message`n`n日志：$OutLog`n$ErrLog",
            "ProjectHub 启动失败",
            [System.Windows.Forms.MessageBoxButtons]::OK,
            [System.Windows.Forms.MessageBoxIcon]::Error
        ) | Out-Null
    } catch {
        # 没有图形界面时只写控制台
    }
    exit 1
}

function Get-NormalizedPath([string]$Path) {
    if (-not $Path) { return "" }
    try { return [System.IO.Path]::GetFullPath($Path).TrimEnd('\') } catch { return $Path.TrimEnd('\') }
}

function Get-HubHealth([int]$TargetPort, [string]$HostName) {
    $urlHost = $HostName
    if ($urlHost -in @("0.0.0.0", "::", "[::]")) { $urlHost = "127.0.0.1" }
    try {
        $response = Invoke-WebRequest -UseBasicParsing -Uri "http://${urlHost}:$TargetPort/api/health" -TimeoutSec 2
        if ($response.StatusCode -ne 200) { return $null }
        $payload = $response.Content | ConvertFrom-Json
        if (-not $payload.ok) { return $null }
        return $payload
    } catch {
        return $null
    }
}

function Test-SameInstance($Health) {
    if (-not $Health) { return $false }
    $instanceRoot = [string]$Health.root_dir
    if ($instanceRoot -and ((Get-NormalizedPath $instanceRoot) -ieq $ExpectedRoot)) { return $true }
    # 兼容还没有 root_dir 字段的旧版服务：同一份 config 路径也算当前实例。
    $instanceConfig = [string]$Health.config
    if ($instanceConfig -and ((Get-NormalizedPath $instanceConfig) -ieq (Get-NormalizedPath $ConfigPath))) { return $true }
    return $false
}

function Get-RuntimePort {
    if (-not (Test-Path -LiteralPath $RuntimePath)) { return 0 }
    try {
        $record = Get-Content -LiteralPath $RuntimePath -Raw -Encoding UTF8 | ConvertFrom-Json
        if (-not $record.port -or -not $record.root_dir) { return 0 }
        if ((Get-NormalizedPath ([string]$record.root_dir)) -ine $ExpectedRoot) { return 0 }
        return [int]$record.port
    } catch {
        return 0
    }
}

function Save-Runtime([int]$TargetPort, [int]$ProcessId, [string]$InstanceId) {
    $urlHost = $EffectiveHost
    if ($urlHost -in @("0.0.0.0", "::", "[::]")) { $urlHost = "127.0.0.1" }
    $record = [ordered]@{
        schema = 1
        instance_id = $InstanceId
        root_dir = $ExpectedRoot
        config = (Get-NormalizedPath $ConfigPath)
        url = "http://${urlHost}:$TargetPort"
        port = $TargetPort
        pid = $ProcessId
        started_at = (Get-Date).ToString("yyyy-MM-dd HH:mm:ss")
    }
    $record | ConvertTo-Json | Set-Content -LiteralPath $RuntimePath -Encoding UTF8
}

function Test-PortFree([int]$TargetPort) {
    try {
        $listener = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Loopback, $TargetPort)
        $listener.Start()
        $listener.Stop()
        return $true
    } catch {
        return $false
    }
}

function Open-Instance([int]$TargetPort) {
    $urlHost = $EffectiveHost
    if ($urlHost -in @("0.0.0.0", "::", "[::]")) { $urlHost = "127.0.0.1" }
    $url = "http://${urlHost}:$TargetPort"
    if (-not $NoBrowser) { Start-Process $url }
    Write-Host "[ProjectHub] 正在使用当前目录的实例：$url"
    exit 0
}

if (-not (Test-Path -LiteralPath $ConfigPath)) {
    Show-Failure "找不到配置文件：$ConfigPath。请先从 config\projects.example.json 复制一份。"
}
if (-not (Test-Path -LiteralPath $ServerPath)) {
    Show-Failure "找不到服务入口：$ServerPath"
}

try {
    $Config = Get-Content -LiteralPath $ConfigPath -Raw -Encoding UTF8 | ConvertFrom-Json
} catch {
    Show-Failure "config\projects.json 不是合法 JSON：$($_.Exception.Message)"
}

$EffectiveHost = if ($BindHost) { $BindHost } else { [string]$Config.server.host }
$EffectivePort = if ($Port -gt 0) { $Port } else { [int]$Config.server.port }
if (-not $EffectiveHost) { $EffectiveHost = "127.0.0.1" }
if (-not $EffectivePort) { $EffectivePort = 8765 }

# 1) 先看当前目录上次启动的实例是否还活着。
$RuntimePort = Get-RuntimePort
if ($RuntimePort -gt 0) {
    $runtimeHealth = Get-HubHealth $RuntimePort $EffectiveHost
    if (Test-SameInstance $runtimeHealth) {
        Save-Runtime $RuntimePort ([int]$runtimeHealth.pid) ([string]$runtimeHealth.instance_id)
        Open-Instance $RuntimePort
    }
}

# 2) 再看配置端口。健康响应必须属于当前目录，不能只看“它是 ProjectHub”。
$configuredHealth = Get-HubHealth $EffectivePort $EffectiveHost
if (Test-SameInstance $configuredHealth) {
    Save-Runtime $EffectivePort ([int]$configuredHealth.pid) ([string]$configuredHealth.instance_id)
    Open-Instance $EffectivePort
}

if (-not (Test-Path -LiteralPath $LogDir)) {
    New-Item -ItemType Directory -Path $LogDir -Force | Out-Null
}

$StartPort = 0
if ($Port -gt 0) {
    # 显式指定端口时不自动改端口，避免调用方以为服务在指定端口上。
    if ($configuredHealth) {
        $other = if ($configuredHealth.config) { [string]$configuredHealth.config } else { "（未报告配置路径）" }
        Show-Failure "端口 $Port 已被另一套 ProjectHub 占用：$other。请换一个 -Port，或先停止那套实例。"
    }
    if (-not (Test-PortFree $Port)) {
        Show-Failure "端口 $Port 已被其他程序占用。请换一个 -Port。"
    }
    $StartPort = $Port
} else {
    if (-not $configuredHealth) {
        if (-not (Test-PortFree $EffectivePort)) {
            Show-Failure "端口 $EffectivePort 已被其他程序占用（不是可识别的 ProjectHub）。请修改 config\projects.json 的 server.port，或用 -Port 指定端口。"
        }
        $StartPort = $EffectivePort
    } else {
        # 配置端口上是另一套安装：给当前目录另找一个空闲端口，绝不把浏览器指向它。
        $limit = [Math]::Min(65535, $EffectivePort + 20)
        for ($candidate = $EffectivePort + 1; $candidate -le $limit; $candidate++) {
            if (Test-PortFree $candidate) { $StartPort = $candidate; break }
        }
        if ($StartPort -eq 0) {
            Show-Failure "端口 $EffectivePort 已被另一套 ProjectHub 占用，且后面 20 个端口都不可用。请先停止那套实例，或修改 server.port。"
        }
        $other = if ($configuredHealth.config) { [string]$configuredHealth.config } else { "（未报告配置路径）" }
        Write-Host "[ProjectHub] 端口 $EffectivePort 属于另一套安装：$other" -ForegroundColor Yellow
        Write-Host "[ProjectHub] 当前目录改用端口 $StartPort。" -ForegroundColor Yellow
    }
}

# 优先用 pythonw，避免后台服务弹出控制台窗口
$Python = $null
$PythonArgs = @()
$candidates = @()
if ($env:PROJECTHUB_PYTHON) {
    $candidates += @{ Cmd = $env:PROJECTHUB_PYTHON; Pre = @() }
}
$candidates += @(@{ Cmd = "python"; Pre = @() }, @{ Cmd = "py"; Pre = @("-3") })

foreach ($candidate in $candidates) {
    try {
        $probe = & $candidate.Cmd @($candidate.Pre + @("-c", "import sys; print(sys.version.split()[0])")) 2>$null
        if ($LASTEXITCODE -eq 0 -and $probe) {
            & $candidate.Cmd @($candidate.Pre + @("-c", "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)"))
            if ($LASTEXITCODE -eq 0) {
                $Python = $candidate.Cmd
                $PythonArgs = $candidate.Pre
                break
            }
        }
    } catch {
        continue
    }
}
if (-not $Python) {
    Show-Failure "未找到 Python 3.10+。请安装 Python，或设置 PROJECTHUB_PYTHON。"
}

$PythonExe = $Python
try {
    $resolved = (Get-Command $Python -ErrorAction Stop).Source
    $pythonw = Join-Path (Split-Path -Parent $resolved) "pythonw.exe"
    if (Test-Path -LiteralPath $pythonw) { $PythonExe = $pythonw }
} catch {
    # 保留原命令
}

$ServerArgs = @($PythonArgs + @($ServerPath, "--host", $EffectiveHost, "--port", "$StartPort"))
# Windows PowerShell 5.1 的 Start-Process -ArgumentList 不会替数组元素加引号；
# 安装目录可能含空格，必须自己拼一条带引号的命令行。
function Quote-Argument([string]$Value) {
    if ($Value -match '[\s"]') {
        return '"' + ($Value -replace '"', '\"') + '"'
    }
    return $Value
}
$ArgumentLine = ($ServerArgs | ForEach-Object { Quote-Argument ([string]$_) }) -join " "
try {
    $serverProcess = Start-Process -FilePath $PythonExe -ArgumentList $ArgumentLine -WorkingDirectory $Root `
        -WindowStyle Hidden -RedirectStandardOutput $OutLog -RedirectStandardError $ErrLog -PassThru
} catch {
    Show-Failure "无法启动服务进程：$($_.Exception.Message)"
}

$deadline = (Get-Date).AddSeconds(30)
while ((Get-Date) -lt $deadline) {
    Start-Sleep -Milliseconds 400
    $startedHealth = Get-HubHealth $StartPort $EffectiveHost
    if (Test-SameInstance $startedHealth) {
        Save-Runtime $StartPort $serverProcess.Id ([string]$startedHealth.instance_id)
        Open-Instance $StartPort
    }
    $serverProcess.Refresh()
    if ($serverProcess.HasExited) { break }
}

if (-not $serverProcess.HasExited) {
    try { Stop-Process -Id $serverProcess.Id -Force -ErrorAction SilentlyContinue } catch { }
}

$detail = ""
foreach ($path in @($ErrLog, $OutLog)) {
    if (Test-Path -LiteralPath $path) {
        $tail = Get-Content -LiteralPath $path -Tail 12 -ErrorAction SilentlyContinue
        if ($tail) { $detail += "`n`n$path`n" + ($tail -join "`n") }
    }
}
Show-Failure "服务在 30 秒内没有就绪，或启动后的实例不属于当前目录。$detail"

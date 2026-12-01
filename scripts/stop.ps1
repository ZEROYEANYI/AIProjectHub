#requires -Version 5.1
<#
.SYNOPSIS
  停止当前目录的 ProjectHub 本地服务。
.DESCRIPTION
  只停止“当前解压目录”的 src\server.py，不会误停另一套安装：
  - 优先读 logs/instance.json 记录的实际端口；
  - 再回退到 config/projects.json 的端口；
  - 结束前校验监听进程的命令行确实指向当前目录的服务入口。
  端口未监听时直接返回成功。
.EXAMPLE
  powershell -NoProfile -ExecutionPolicy Bypass -File scripts\stop.ps1
#>
param(
    [int]$Port = 0
)

$ErrorActionPreference = "Stop"

$Root = Split-Path -Parent $PSScriptRoot
$ExpectedRoot = [System.IO.Path]::GetFullPath($Root).TrimEnd('\')
$ConfigPath = Join-Path $Root "config\projects.json"
$ServerPath = Join-Path $Root "src\server.py"
$RuntimePath = Join-Path $Root "logs\instance.json"

function Get-NormalizedPath([string]$Path) {
    if (-not $Path) { return "" }
    try { return [System.IO.Path]::GetFullPath($Path).TrimEnd('\') } catch { return $Path.TrimEnd('\') }
}

function Get-RuntimeRecord {
    if (-not (Test-Path -LiteralPath $RuntimePath)) { return $null }
    try {
        $record = Get-Content -LiteralPath $RuntimePath -Raw -Encoding UTF8 | ConvertFrom-Json
        if (-not $record.port -or -not $record.root_dir) { return $null }
        if ((Get-NormalizedPath ([string]$record.root_dir)) -ine $ExpectedRoot) { return $null }
        return $record
    } catch {
        return $null
    }
}

function Get-RuntimePort {
    $record = Get-RuntimeRecord
    if (-not $record) { return 0 }
    return [int]$record.port
}

function Get-EndpointRecordPath {
    if ($env:PROJECTHUB_ENDPOINT) {
        return [System.IO.Path]::GetFullPath($env:PROJECTHUB_ENDPOINT)
    }
    $base = $env:LOCALAPPDATA
    if (-not $base) {
        $base = Join-Path $env:USERPROFILE "AppData\\Local"
    }
    return Join-Path $base "ProjectHub\\run-endpoint.json"
}

function Get-RegistryDir {
    return Join-Path (Split-Path -Parent (Get-EndpointRecordPath)) "endpoints"
}

function Remove-OwnEndpoint([string]$InstanceId, [int]$ProcessId) {
    # 正常 stop 也要清理发现记录；只删本实例（instance_id）或本目录+本 PID 的记录。
    $paths = @()
    $recordPath = Get-EndpointRecordPath
    $registryDir = Get-RegistryDir
    $paths += $recordPath
    if ($InstanceId) {
        $paths += Join-Path $registryDir "$InstanceId.json"
    }
    if (Test-Path -LiteralPath $registryDir) {
        $paths += @(Get-ChildItem -LiteralPath $registryDir -Filter "*.json" -File -ErrorAction SilentlyContinue |
            ForEach-Object { $_.FullName })
    }
    foreach ($path in ($paths | Select-Object -Unique)) {
        if (-not (Test-Path -LiteralPath $path)) { continue }
        try {
            $record = Get-Content -LiteralPath $path -Raw -Encoding UTF8 | ConvertFrom-Json
        } catch {
            continue
        }
        $sameInstance = $InstanceId -and ([string]$record.instance_id -ieq $InstanceId)
        $sameProcess = $ProcessId -gt 0 -and ([int]$record.pid -eq $ProcessId)
        $sameRoot = $record.root_dir -and ((Get-NormalizedPath ([string]$record.root_dir)) -ieq $ExpectedRoot)
        if ($sameInstance -or ($sameProcess -and $sameRoot)) {
            Remove-Item -LiteralPath $path -Force -ErrorAction SilentlyContinue
        }
    }
}

function Get-OwnHealth([int]$TargetPort) {
    try {
        $response = Invoke-WebRequest -UseBasicParsing -Uri "http://127.0.0.1:$TargetPort/api/health" -TimeoutSec 2
        if ($response.StatusCode -ne 200) { return $null }
        $payload = $response.Content | ConvertFrom-Json
        if (-not $payload.ok) { return $null }
        if ($payload.root_dir -and ((Get-NormalizedPath ([string]$payload.root_dir)) -ieq $ExpectedRoot)) { return $payload }
        if ($payload.config -and ((Get-NormalizedPath ([string]$payload.config)) -ieq (Get-NormalizedPath $ConfigPath))) { return $payload }
    } catch {
        return $null
    }
    return $null
}

function Test-OwnHealth([int]$TargetPort) {
    return $null -ne (Get-OwnHealth $TargetPort)
}

function Test-OwnProcess($Process) {
    if (-not $Process) { return $false }
    $commandLine = [string]$Process.CommandLine
    if (-not $commandLine) { return $false }
    $normalizedCommand = $commandLine.Replace('/', '\')
    $expectedServer = (Get-NormalizedPath $ServerPath).Replace('/', '\')
    return $normalizedCommand.IndexOf($expectedServer, [System.StringComparison]::OrdinalIgnoreCase) -ge 0
}

if (-not (Test-Path -LiteralPath $ConfigPath)) {
    throw "找不到配置文件：$ConfigPath"
}

$Config = Get-Content -LiteralPath $ConfigPath -Raw -Encoding UTF8 | ConvertFrom-Json
$ConfiguredPort = [int]$Config.server.port
if (-not $ConfiguredPort) { $ConfiguredPort = 8765 }

$candidates = @()
if ($Port -gt 0) {
    $candidates += $Port
} else {
    $runtimePort = Get-RuntimePort
    if ($runtimePort -gt 0) { $candidates += $runtimePort }
    $candidates += $ConfiguredPort
}
$candidates = @($candidates | Select-Object -Unique)

foreach ($candidatePort in $candidates) {
    $listener = Get-NetTCPConnection -LocalPort $candidatePort -State Listen -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if (-not $listener) { continue }

    $processId = [int]$listener.OwningProcess
    $process = Get-CimInstance Win32_Process -Filter "ProcessId = $processId" -ErrorAction SilentlyContinue
    if (-not $process) {
        if ($Port -gt 0) {
            throw "端口 $candidatePort 被进程 $processId 占用，但无法读取进程信息；未自动结束。"
        }
        continue
    }

    $ownHealth = Get-OwnHealth $candidatePort
    if (-not (Test-OwnProcess $process) -and -not $ownHealth) {
        if ($Port -gt 0) {
            $other = [string]$process.CommandLine
            throw "端口 $candidatePort 属于另一套安装或别的程序，不是当前目录的 ProjectHub；未自动结束。`n$other"
        }
        continue
    }

    $runtimeRecord = Get-RuntimeRecord
    $instanceId = ""
    if ($ownHealth -and $ownHealth.instance_id) {
        $instanceId = [string]$ownHealth.instance_id
    } elseif ($runtimeRecord -and $runtimeRecord.instance_id) {
        $instanceId = [string]$runtimeRecord.instance_id
    }

    Stop-Process -Id $processId -Force
    $deadline = (Get-Date).AddSeconds(5)
    while ((Get-Date) -lt $deadline) {
        if (-not (Get-Process -Id $processId -ErrorAction SilentlyContinue)) { break }
        Start-Sleep -Milliseconds 150
    }
    Write-Host "[ProjectHub] 已停止当前目录在端口 $candidatePort 上的服务（PID $processId）。"

    if ((Get-RuntimePort) -eq $candidatePort -and (Test-Path -LiteralPath $RuntimePath)) {
        Remove-Item -LiteralPath $RuntimePath -Force -ErrorAction SilentlyContinue
    }
    Remove-OwnEndpoint $instanceId $processId
    exit 0
}

# 没有监听进程时也清理本目录残留的发现记录（只在本目录服务确实未运行时）。
$runtimeRecord = Get-RuntimeRecord
if ($runtimeRecord) {
    $runtimePid = 0
    if ($runtimeRecord.pid) { $runtimePid = [int]$runtimeRecord.pid }
    $alive = if ($runtimePid -gt 0) { Get-Process -Id $runtimePid -ErrorAction SilentlyContinue } else { $null }
    if (-not $alive) {
        Remove-OwnEndpoint ([string]$runtimeRecord.instance_id) $runtimePid
        Remove-Item -LiteralPath $RuntimePath -Force -ErrorAction SilentlyContinue
    }
}

if ($Port -gt 0) {
    Write-Host "[ProjectHub] 端口 $Port 没有当前目录的 ProjectHub 在运行。"
} else {
    Write-Host "[ProjectHub] 当前目录的 ProjectHub 没有在运行。"
}
exit 0

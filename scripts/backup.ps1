<#
.SYNOPSIS
  备份 ProjectHub 的 SQLite 数据库与配置。

.DESCRIPTION
  使用 SQLite 在线备份 API（sqlite3.Connection.backup），服务运行中也可以安全执行。
  输出目录默认 backups\<yyyyMMdd-HHmmss>\，包含 projecthub.db 与 projects.json。

.EXAMPLE
  powershell -NoProfile -ExecutionPolicy Bypass -File scripts\backup.ps1

.EXAMPLE
  powershell -NoProfile -ExecutionPolicy Bypass -File scripts\backup.ps1 -OutDir D:\Backups\ProjectHub
#>
param(
    [string]$OutDir = ""
)

$ErrorActionPreference = "Stop"

$Root = Split-Path -Parent $PSScriptRoot
$ConfigPath = Join-Path $Root "config\projects.json"
$DbPath = Join-Path $Root "data\projecthub.db"

function Stop-WithError([string]$Message, [int]$Code = 1) {
    Write-Host "[ProjectHub] 备份失败：$Message" -ForegroundColor Red
    exit $Code
}

if (-not (Test-Path -LiteralPath $ConfigPath)) {
    Stop-WithError "找不到配置文件 $ConfigPath"
}
if (-not (Test-Path -LiteralPath $DbPath)) {
    Stop-WithError "数据库不存在：$DbPath（先启动一次服务完成初始化）"
}

$Python = $null
$PythonArgs = @()
foreach ($candidate in @(@{ Cmd = "python"; Pre = @() }, @{ Cmd = "py"; Pre = @("-3") })) {
    try {
        $probe = & $candidate.Cmd @($candidate.Pre + @("-c", "import sqlite3, sys; print(sys.version.split()[0])")) 2>$null
        if ($LASTEXITCODE -eq 0 -and $probe) {
            $Python = $candidate.Cmd
            $PythonArgs = $candidate.Pre
            break
        }
    } catch {
        continue
    }
}
if (-not $Python) {
    Stop-WithError "未找到 Python 3.10+。"
}

$Stamp = Get-Date -Format "yyyyMMdd-HHmmss"
$TargetDir = if ($OutDir) { Join-Path $OutDir $Stamp } else { Join-Path $Root "backups\$Stamp" }
New-Item -ItemType Directory -Path $TargetDir -Force | Out-Null

$BackupPy = Join-Path $Root "scripts\backup_db.py"

$BackupDb = Join-Path $TargetDir "projecthub.db"
& $Python @($PythonArgs + @($BackupPy, $DbPath, $BackupDb))
if ($LASTEXITCODE -ne 0) {
    Stop-WithError "SQLite 备份写入失败（退出码 $LASTEXITCODE）"
}

Copy-Item -LiteralPath $ConfigPath -Destination (Join-Path $TargetDir "projects.json") -Force

$Size = (Get-Item -LiteralPath $BackupDb).Length
Write-Host "[ProjectHub] 备份完成：$TargetDir" -ForegroundColor Green
Write-Host "[ProjectHub]   projecthub.db  $([math]::Round($Size / 1KB, 1)) KB"
Write-Host "[ProjectHub]   projects.json"
Write-Host "[ProjectHub] 恢复：停止服务后，把 projecthub.db 覆盖回 data\，projects.json 覆盖回 config\，再启动。"

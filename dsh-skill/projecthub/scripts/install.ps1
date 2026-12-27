[CmdletBinding()]
param(
    [string]$Dest = ""
)

$ErrorActionPreference = "Stop"

$Source = Split-Path -Parent $PSScriptRoot
if (-not (Test-Path (Join-Path $Source "SKILL.md"))) {
    throw "找不到 SKILL.md，请在 skill 目录的 scripts 下运行本脚本。"
}
if (-not $Dest) {
    if ($env:DSH_HOME) {
        $root = Join-Path $env:DSH_HOME "skills"
    } else {
        $root = Join-Path $env:USERPROFILE ".dsh\skills"
    }
    $Dest = Join-Path $root "projecthub"
}

New-Item -ItemType Directory -Force -Path $Dest | Out-Null
$scriptDir = Join-Path $Dest "scripts"
New-Item -ItemType Directory -Force -Path $scriptDir | Out-Null

Copy-Item (Join-Path $Source "SKILL.md") (Join-Path $Dest "SKILL.md") -Force
Copy-Item (Join-Path $Source "APPENDIX.md") (Join-Path $Dest "APPENDIX.md") -Force
Copy-Item (Join-Path $Source "README.md") (Join-Path $Dest "README.md") -Force
Get-ChildItem (Join-Path $Source "scripts\*.py") | ForEach-Object {
    Copy-Item $_.FullName (Join-Path $scriptDir $_.Name) -Force
}

Write-Host "已安装 projecthub skill 到：$Dest"
Write-Host "重开 DSH 会话后生效。自检："
Write-Host "  python `"$scriptDir\projecthub_client.py`" discover"

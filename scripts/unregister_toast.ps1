param(
    [string]$HubRoot = ""
)

$ErrorActionPreference = "Stop"
if (-not $HubRoot) { $HubRoot = Split-Path -Parent $PSScriptRoot }
$HubRoot = (Resolve-Path $HubRoot).Path

$protocolKey = "HKCU:\Software\Classes\projecthub"
if (Test-Path $protocolKey) { Remove-Item -Path $protocolKey -Recurse -Force }

$startMenu = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs"
$shortcutPath = Join-Path $startMenu "ProjectHub.lnk"
if (Test-Path $shortcutPath) { Remove-Item -LiteralPath $shortcutPath -Force }

Write-Output "PROTOCOL=removed"
Write-Output "SHORTCUT=removed"
Write-Output "HUB=$HubRoot"

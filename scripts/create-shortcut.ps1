#requires -Version 5.1
<#
.SYNOPSIS
  在桌面创建 ProjectHub 快捷方式。
.DESCRIPTION
  快捷方式调用 scripts/launch.ps1：服务未运行时后台启动，再打开浏览器。
.EXAMPLE
  powershell -NoProfile -ExecutionPolicy Bypass -File scripts\create-shortcut.ps1
.EXAMPLE
  powershell -File scripts\create-shortcut.ps1 -Name "项目中枢" -DesktopPath D:\Shortcuts
#>
param(
    [string]$Name = "ProjectHub",
    [string]$DesktopPath = "",
    [switch]$Tray
)

$ErrorActionPreference = "Stop"

$Root = Split-Path -Parent $PSScriptRoot
if ($Tray -and !$PSBoundParameters.ContainsKey("Name")) { $Name = "ProjectHub Tray" }
$EntryScript = if ($Tray) { "tray.ps1" } else { "launch.ps1" }
$LaunchPath = Join-Path $PSScriptRoot $EntryScript

if (-not (Test-Path -LiteralPath $LaunchPath)) {
    throw "找不到启动脚本：$LaunchPath"
}
if (-not $DesktopPath) {
    $DesktopPath = [Environment]::GetFolderPath("Desktop")
}
if (-not (Test-Path -LiteralPath $DesktopPath)) {
    New-Item -ItemType Directory -Path $DesktopPath -Force | Out-Null
}

$PowerShellExe = Join-Path $env:SystemRoot "System32\WindowsPowerShell\v1.0\powershell.exe"
$ShortcutPath = Join-Path $DesktopPath "$Name.lnk"
$StaFlag = if ($Tray) { " -STA" } else { "" }
$Arguments = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden$StaFlag -File `"$LaunchPath`""

$shell = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut($ShortcutPath)
$shortcut.TargetPath = $PowerShellExe
$shortcut.Arguments = $Arguments
$shortcut.WorkingDirectory = $Root
$shortcut.WindowStyle = 7
$shortcut.IconLocation = (Join-Path $PSScriptRoot "projecthub-brand.ico") + ",0"
$shortcut.Description = "启动 ProjectHub 并打开本地管理面板"
$shortcut.Save()

Write-Host "[ProjectHub] 已创建快捷方式：$ShortcutPath"
Write-Host "[ProjectHub] 目标：$PowerShellExe $Arguments"

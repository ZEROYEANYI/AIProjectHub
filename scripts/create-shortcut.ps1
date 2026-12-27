#requires -Version 5.1
<#
.SYNOPSIS
  在桌面创建 ProjectHub 快捷方式。
.DESCRIPTION
  普通快捷方式调用 scripts/launch.ps1：服务未运行时后台启动，再打开浏览器。
  -Tray 创建托盘快捷方式：双击立即启动托盘并自动在后台启动本地服务（不自动开浏览器）。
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

# 图标不能直接引用项目目录内的 .ico：若项目目录带 Low 完整性标签（例如 Codex 沙箱写入的 ACL），
# Explorer 桌面不会加载其中的图标，快捷方式会显示空白。统一复制到用户 LocalAppData 再引用。
$SourceIcon = Join-Path $PSScriptRoot "projecthub-brand.ico"
$IconDir = Join-Path $env:LOCALAPPDATA "ProjectHub"
$IconForShortcut = $SourceIcon
try {
    New-Item -ItemType Directory -Path $IconDir -Force | Out-Null
    $StagedIcon = Join-Path $IconDir "projecthub-brand.ico"
    Copy-Item -LiteralPath $SourceIcon -Destination $StagedIcon -Force
    $IconForShortcut = $StagedIcon
} catch {
    Write-Warning "[ProjectHub] 图标复制到 $IconDir 失败，回退为引用项目内图标：$_"
}

$shell = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut($ShortcutPath)
$shortcut.TargetPath = $PowerShellExe
$shortcut.Arguments = $Arguments
$shortcut.WorkingDirectory = $Root
$shortcut.WindowStyle = 7
$shortcut.IconLocation = $IconForShortcut + ",0"
$shortcut.Description = if ($Tray) { "启动 ProjectHub 托盘并自动启动本地服务" } else { "启动 ProjectHub 并打开本地管理面板" }
$shortcut.Save()

Write-Host "[ProjectHub] 已创建快捷方式：$ShortcutPath"
Write-Host "[ProjectHub] 图标：$IconForShortcut"
Write-Host "[ProjectHub] 目标：$PowerShellExe $Arguments"

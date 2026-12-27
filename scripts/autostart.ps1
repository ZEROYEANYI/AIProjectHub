#requires -Version 5.1
<#
.SYNOPSIS
  查看、启用或禁用当前 ProjectHub 目录的开机自启。
.DESCRIPTION
  仅在当前用户的 Windows 启动文件夹创建或移除 "ProjectHub Tray.lnk"，
  指向当前目录的 scripts\tray.ps1；不需要管理员权限，不写注册表。
  登录后托盘会自动在后台启动当前实例的本地服务。
.EXAMPLE
  powershell -NoProfile -ExecutionPolicy Bypass -File scripts\autostart.ps1
.EXAMPLE
  powershell -NoProfile -ExecutionPolicy Bypass -File scripts\autostart.ps1 -Action enable
.EXAMPLE
  powershell -NoProfile -ExecutionPolicy Bypass -File scripts\autostart.ps1 -Action disable
#>
param(
    [ValidateSet("status", "enable", "disable")]
    [string]$Action = "status",
    [string]$StartupDir = ""
)

$ErrorActionPreference = "Stop"
$Root = [System.IO.Path]::GetFullPath((Split-Path -Parent $PSScriptRoot)).TrimEnd('\')
$TrayPath = Join-Path $PSScriptRoot "tray.ps1"
$PowerShellExe = Join-Path $env:SystemRoot "System32\WindowsPowerShell\v1.0\powershell.exe"
$IconSource = Join-Path $PSScriptRoot "projecthub-brand.ico"

if (-not (Test-Path -LiteralPath $TrayPath -PathType Leaf)) {
    throw "找不到托盘脚本：$TrayPath"
}
if (-not $StartupDir) {
    $StartupDir = [Environment]::GetFolderPath("Startup")
}
if (-not $StartupDir) {
    throw "无法定位当前用户的启动文件夹。"
}
$StartupDir = [System.IO.Path]::GetFullPath($StartupDir)
$ShortcutPath = Join-Path $StartupDir "ProjectHub Tray.lnk"

function Get-AutoStartArguments {
    return '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -STA -File "' + $TrayPath + '"'
}

function Test-OwnAutoStart {
    if (-not (Test-Path -LiteralPath $ShortcutPath -PathType Leaf)) { return $false }
    try {
        $shell = New-Object -ComObject WScript.Shell
        $shortcut = $shell.CreateShortcut($ShortcutPath)
        $target = [System.IO.Path]::GetFullPath([string]$shortcut.TargetPath)
        if ($target -ine $PowerShellExe) { return $false }
        $workDir = [string]$shortcut.WorkingDirectory
        if (-not $workDir) { return $false }
        if ([System.IO.Path]::GetFullPath($workDir).TrimEnd('\') -ine $Root) { return $false }
        return ([string]$shortcut.Arguments -like "*$TrayPath*")
    } catch {
        return $false
    }
}

function Get-AutoStartIcon {
    $staged = Join-Path $env:LOCALAPPDATA "ProjectHub\projecthub-brand.ico"
    try {
        New-Item -ItemType Directory -Path (Split-Path -Parent $staged) -Force | Out-Null
        Copy-Item -LiteralPath $IconSource -Destination $staged -Force
        return $staged
    } catch {
        return $IconSource
    }
}

function Enable-OwnAutoStart {
    New-Item -ItemType Directory -Path $StartupDir -Force | Out-Null
    $shell = New-Object -ComObject WScript.Shell
    $shortcut = $shell.CreateShortcut($ShortcutPath)
    $shortcut.TargetPath = $PowerShellExe
    $shortcut.Arguments = Get-AutoStartArguments
    $shortcut.WorkingDirectory = $Root
    $shortcut.WindowStyle = 7
    $shortcut.IconLocation = (Get-AutoStartIcon) + ",0"
    $shortcut.Description = "登录 Windows 后自动启动 ProjectHub 托盘与本地服务"
    $shortcut.Save()
}

function Disable-OwnAutoStart {
    if (Test-Path -LiteralPath $ShortcutPath -PathType Leaf) {
        Remove-Item -LiteralPath $ShortcutPath -Force
    }
}

switch ($Action) {
    "status" {
        if (Test-OwnAutoStart) { Write-Output "enabled" } else { Write-Output "disabled" }
    }
    "enable" {
        Enable-OwnAutoStart
        Write-Output "enabled"
    }
    "disable" {
        Disable-OwnAutoStart
        Write-Output "disabled"
    }
}

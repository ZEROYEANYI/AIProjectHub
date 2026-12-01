[CmdletBinding()]
param(
    [switch]$Yes
)

$ErrorActionPreference = "Stop"

if ($env:DSH_HOME) {
    $root = Join-Path $env:DSH_HOME "skills"
} else {
    $root = Join-Path $env:USERPROFILE ".dsh\skills"
}
$target = Join-Path $root "projecthub"

if (-not $Yes) {
    Write-Host "将删除：$target"
    Write-Host "确认请加 -Yes 重跑。"
    exit 2
}
if (-not (Test-Path $target)) {
    Write-Host "未安装：$target"
    exit 0
}

$resolved = (Resolve-Path $target).Path
$parent = Split-Path -Parent $resolved
$leaf = Split-Path -Leaf $resolved
if ($leaf -ne "projecthub" -or $parent -ne (Resolve-Path $root).Path) {
    throw "路径校验失败，拒绝删除：$resolved"
}

Remove-Item -Recurse -Force $resolved
Write-Host "已删除：$resolved"

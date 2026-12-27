#requires -Version 5.1

<#

.SYNOPSIS

  制作可独立安装的 ProjectHub Windows 分发包。

.DESCRIPTION

  只打包通用代码、页面、脚本、示例配置和说明；不包含本机 config/projects.json、

  data、logs、backups、docs、桌面快捷方式或任何测试产物。

  包内生成 DIST_MANIFEST.txt（文件清单 + SHA-256）。

.EXAMPLE

  powershell -NoProfile -ExecutionPolicy Bypass -File scripts\build-dist.ps1

#>

param(

    [string]$OutDir = ""

)



$ErrorActionPreference = "Stop"



$Root = Split-Path -Parent $PSScriptRoot

if (-not $OutDir) {

    $OutDir = Join-Path $Root "dist"

}

$OutDir = [System.IO.Path]::GetFullPath($OutDir)

New-Item -ItemType Directory -Path $OutDir -Force | Out-Null



# 从服务端源码读取版本，避免手写版本号与运行版本不一致。

$ServerSource = Get-Content -LiteralPath (Join-Path $Root "src\server.py") -Raw -Encoding UTF8

$VersionMatch = [regex]::Match($ServerSource, 'APP_VERSION\s*=\s*"([^"]+)"')

if (-not $VersionMatch.Success) {

    throw "无法从 src\server.py 读取 APP_VERSION"

}

$Version = $VersionMatch.Groups[1].Value



# 明确的分发清单：只允许这些相对路径进入 ZIP。

$Include = @(

    "README.md",
    "LICENSE",

    ".gitignore",

    "config\projects.example.json",

    "src\server.py",

    "src\database.py",

    "src\project_manager.py",

    "src\task_manager.py",

    "src\git_reader.py",

    "src\collaboration.py",

    "src\task_backup.py",

    "src\adapters\ai_handoff.py",

    "web\index.html",

    "web\style.css",

    "web\app.js",

    "scripts\start.ps1",

    "scripts\stop.ps1",

    "scripts\launch.ps1",

    "scripts\projecthub-brand.ico",

    "scripts\tray.ps1",

    "scripts\autostart.ps1",

    "scripts\focus_task.ps1",

    "scripts\focus_task.vbs",

    "scripts\desktop_toast.ps1",

    "scripts\register_toast.ps1",

    "scripts\unregister_toast.ps1",

    "scripts\create-shortcut.ps1",

    "scripts\backup.ps1",

    "scripts\backup_db.py",

    "tests\test_projecthub.py",

    "tests\test_collaboration.py",

    "dsh-skill\projecthub\SKILL.md",

    "dsh-skill\projecthub\APPENDIX.md",

    "dsh-skill\projecthub\README.md",

    "dsh-skill\projecthub\scripts\projecthub_client.py",

    "dsh-skill\projecthub\scripts\install.ps1",

    "dsh-skill\projecthub\scripts\uninstall.ps1",

    "dsh-skill\projecthub\tests\test_projecthub_client.py",

    "dsh-skill\projecthub\tests\test_lightweight_flow.py",

    "dsh-skill\projecthub\tests\e2e_delivery.py"

)



$Stage = Join-Path $OutDir (".staging-" + [Guid]::NewGuid().ToString("N"))

$FileName = if ($OutName) { $OutName } else { "ProjectHub-" + $Version + "-win.zip" }
$ZipPath = Join-Path $OutDir $FileName

try {

    New-Item -ItemType Directory -Path $Stage -Force | Out-Null

    foreach ($Relative in $Include) {

        $Source = Join-Path $Root $Relative

        if (-not (Test-Path -LiteralPath $Source -PathType Leaf)) {

            throw "分发清单中的文件不存在：$Relative"

        }

        $Destination = Join-Path $Stage $Relative

        New-Item -ItemType Directory -Path (Split-Path -Parent $Destination) -Force | Out-Null

        Copy-Item -LiteralPath $Source -Destination $Destination -Force

    }



    $ManifestLines = New-Object System.Collections.Generic.List[string]

    $ManifestLines.Add("ProjectHub $Version - Windows distribution manifest")

    $ManifestLines.Add("Generated: " + (Get-Date -Format "yyyy-MM-dd HH:mm:ss"))

    $ManifestLines.Add("")

    $ManifestLines.Add("SHA256                                                           Size  Path")

    foreach ($Relative in $Include) {

        $File = Join-Path $Stage $Relative

        $Hash = (Get-FileHash -LiteralPath $File -Algorithm SHA256).Hash

        $Size = (Get-Item -LiteralPath $File).Length

        $ManifestLines.Add(("{0}  {1,8}  {2}" -f $Hash, $Size, $Relative))

    }

    $ManifestPath = Join-Path $Stage "DIST_MANIFEST.txt"

    [System.IO.File]::WriteAllLines($ManifestPath, $ManifestLines, (New-Object System.Text.UTF8Encoding($false)))



    if (Test-Path -LiteralPath $ZipPath) {

        Remove-Item -LiteralPath $ZipPath -Force

    }

    Add-Type -AssemblyName System.IO.Compression.FileSystem

    [System.IO.Compression.ZipFile]::CreateFromDirectory(

        $Stage, $ZipPath, [System.IO.Compression.CompressionLevel]::Optimal, $false

    )



    $Zip = Get-Item -LiteralPath $ZipPath

    Write-Host "[ProjectHub] 分发包：$($Zip.FullName)"

    Write-Host "[ProjectHub] 版本：$Version；大小：$([math]::Round($Zip.Length / 1KB, 1)) KB；文件：$($Include.Count + 1) 个"

    Write-Host "[ProjectHub] 已排除：config\projects.json、data、logs、backups、docs、*.lnk、dist"

}

finally {

    if (Test-Path -LiteralPath $Stage) {

        Remove-Item -LiteralPath $Stage -Recurse -Force

    }

}

#requires -Version 5.1
param([switch]$SmokeTest, [switch]$NoAutoStart)

$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
Add-Type -AssemblyName System.Net.Http

$root = [IO.Path]::GetFullPath((Split-Path -Parent $PSScriptRoot)).TrimEnd('\')
$configPath = Join-Path $root 'config\projects.json'
$runtimePath = Join-Path $root 'logs\instance.json'
$launchPath = Join-Path $PSScriptRoot 'launch.ps1'
$stopPath = Join-Path $PSScriptRoot 'stop.ps1'
$autoStartPath = Join-Path $PSScriptRoot 'autostart.ps1'
$iconPath = Join-Path $PSScriptRoot 'projecthub-brand.ico'
$powerShell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
if (!(Test-Path -LiteralPath $launchPath -PathType Leaf)) { throw 'ProjectHub launcher missing.' }

function Normalize-Path([string]$path) {
    if (!$path -or ![IO.Path]::IsPathRooted($path)) { return '' }
    try { return [IO.Path]::GetFullPath($path).TrimEnd('\') } catch { return '' }
}

function Get-ProbeUrls {
    $port = 8765
    $address = '127.0.0.1'
    try {
        $cfg = Get-Content -LiteralPath $configPath -Raw -Encoding UTF8 | ConvertFrom-Json
        if ([int]$cfg.server.port -gt 0 -and [int]$cfg.server.port -le 65535) { $port = [int]$cfg.server.port }
        switch ([string]$cfg.server.host) {
            'localhost' { $address = 'localhost' }
            '::1' { $address = '[::1]' }
            '[::1]' { $address = '[::1]' }
            '::' { $address = '[::1]' }
            '[::]' { $address = '[::1]' }
        }
    } catch {}
    $ports = @()
    try {
        $record = Get-Content -LiteralPath $runtimePath -Raw -Encoding UTF8 | ConvertFrom-Json
        $runtimePort = [int]$record.port
        if ((Normalize-Path $record.root_dir) -ieq $root -and $runtimePort -gt 0 -and $runtimePort -le 65535) {
            $ports += $runtimePort
        }
    } catch {}
    @(($ports + @($port)) | Select-Object -Unique | ForEach-Object { 'http://{0}:{1}' -f $address, $_ })
}

function Test-OwnHealth($health) {
    if ($health.ok -ne $true -or $health.app -cne 'ProjectHub') { return $false }
    if ($health.root_dir) { return (Normalize-Path $health.root_dir) -ieq $root }
    return (Normalize-Path $health.config) -ieq $configPath
}

$sha = [Security.Cryptography.SHA256]::Create()
try { $identity = [BitConverter]::ToString($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($root.ToUpperInvariant()))).Replace('-','') }
finally { $sha.Dispose() }
$mutex = New-Object Threading.Mutex($false, "Local\ProjectHub.Tray.$identity")
$ownsMutex = $false
$http = $null; $timer = $null; $menu = $null; $tray = $null; $icon = $null; $ownsIcon = $false; $ui = $null; $state = $null
try {
    try { $ownsMutex = $mutex.WaitOne(0) }
    catch [Threading.AbandonedMutexException] { $ownsMutex = $true }
    if (!$ownsMutex) {
        if ($SmokeTest) { Write-Output 'TRAY_DUPLICATE' }
        return
    }

    [Windows.Forms.Application]::EnableVisualStyles()
    $handler = New-Object Net.Http.HttpClientHandler
    $handler.UseProxy = $false
    $handler.AllowAutoRedirect = $false
    $http = New-Object Net.Http.HttpClient($handler)
    $http.Timeout = [TimeSpan]::FromMilliseconds(1600)
    $http.MaxResponseContentBufferSize = 65536

    $ui = New-Object Windows.Forms.ApplicationContext
    $menu = New-Object Windows.Forms.ContextMenuStrip
    $statusItem = $menu.Items.Add('服务状态：正在检查')
    $statusItem.Enabled = $false
    $openItem = $menu.Items.Add('打开管理面板')
    $tasksItem = $menu.Items.Add('打开任务列表')
    $focusItem = $menu.Items.Add('打开待查看任务')
    $focusItem.Visible = $false
    $startItem = $menu.Items.Add('启动本地服务')
    $stopItem = $menu.Items.Add('停止本地服务')
    $stopItem.Enabled = $false
    $autoStartItem = $menu.Items.Add('开机自启')
    $autoStartItem.Checked = $false
    try {
        $autoStartState = & $powerShell -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File $autoStartPath -Action status 2>$null
        $autoStartItem.Checked = (($autoStartState -join '').Trim() -eq 'enabled')
    } catch {}
    [void]$menu.Items.Add((New-Object Windows.Forms.ToolStripSeparator))
    $exitItem = $menu.Items.Add('退出托盘（服务继续运行）')
    $tray = New-Object Windows.Forms.NotifyIcon
    try { $icon = New-Object Drawing.Icon($iconPath, 32, 32); $ownsIcon = $true }
    catch { $icon = [Drawing.SystemIcons]::Application }
    $tray.Icon = $icon
    $tray.Text = 'ProjectHub'
    $tray.ContextMenuStrip = $menu
    $tray.Visible = $true

    $state = @{
        service = 'checking'; base = $null; version = $null; work = $null; focusWork = $null; focusRequest = $null; urls = @(); cursor = 0
        next = [DateTime]::MinValue; child = $null; destination = $null
        stopping = $false; stopChild = $null
        autoStartBusy = $false
        smokeUntil = [DateTime]::UtcNow.AddSeconds(7)
    }
    function Notify-Tray([string]$message) {
        if (!$SmokeTest) { $tray.ShowBalloonTip(3500,'ProjectHub',$message,[Windows.Forms.ToolTipIcon]::Info) }
    }
    function Set-TrayStatus([string]$kind, [string]$base = '', [string]$version = '') {
        $old = $state.service
        $state.service = $kind; $state.base = $base; $state.version = $version
        $label = if ($kind -eq 'running') {
            $portText = ([uri]$base).Port
            "服务运行中（端口 $portText）"
        } elseif ($state.child) { '服务正在启动' } else { '服务未运行或无法连接' }
        $statusItem.Text = $label
        $tray.Text = "ProjectHub | $label"
        $startItem.Enabled = ($kind -ne 'running' -and !$state.child -and !$state.stopping)
        $stopItem.Enabled = ($kind -eq 'running' -and !$state.stopping)
        if ($old -eq 'running' -and $kind -eq 'offline') { Notify-Tray '暂时连不上本地服务。' }
        if ($old -eq 'offline' -and $kind -eq 'running') { Notify-Tray '本地服务已就绪。' }
        if ($kind -eq 'running' -and $null -ne $state.destination) {
            $target = $state.destination
            $state.destination = $null
            try { Start-Process ($base + $target) -ErrorAction Stop }
            catch { Notify-Tray '无法打开默认浏览器。' }
        }
    }
    function Use-Hub([string]$destination, [switch]$StartOnly) {
        if ($state.base) {
            if (!$StartOnly) {
                try { Start-Process ($state.base + $destination) -ErrorAction Stop }
                catch { Notify-Tray '无法打开默认浏览器。' }
            }
            return
        }
        if (!$StartOnly) { $state.destination = $destination }
        if ($state.child) { return }
        try {
            $argsText = '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "' + $launchPath + '" -NoBrowser'
            $state.child = Start-Process -FilePath $powerShell -ArgumentList $argsText -WorkingDirectory $root -WindowStyle Hidden -PassThru
            $state.next = [DateTime]::MinValue
            $statusItem.Text = '服务正在启动'
            $startItem.Enabled = $false
        } catch {
            $state.destination = $null
            Notify-Tray '无法运行启动脚本。'
        }
    }
    $openItem.Add_Click({ Use-Hub '/' })
    $tasksItem.Add_Click({ Use-Hub '/#tasks' })
    $focusItem.Add_Click({
        if (!$state.focusRequest) { Notify-Tray '当前没有待查看任务。'; return }
        Use-Hub ('/#focus=' + [uri]::EscapeDataString([string]$state.focusRequest.request_id) + '&task=' + [uri]::EscapeDataString([string]$state.focusRequest.task_id))
    })
    $startItem.Add_Click({ Use-Hub -StartOnly })
    $stopItem.Add_Click({
        if ($state.stopping) { return }
        if (!$state.base -and !$state.child) { Notify-Tray '本地服务没有在运行。'; return }
        $state.stopping = $true
        $state.destination = $null
        $startItem.Enabled = $false
        $stopItem.Enabled = $false
        $statusItem.Text = '正在停止服务'
        $tray.Text = 'ProjectHub | 正在停止服务'
        try {
            $argsText = '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "' + $stopPath + '"'
            $state.stopChild = Start-Process -FilePath $powerShell -ArgumentList $argsText -WorkingDirectory $root -WindowStyle Hidden -PassThru
        } catch {
            $state.stopping = $false
            $state.stopChild = $null
            $state.next = [DateTime]::MinValue
            Notify-Tray '无法运行停止脚本。'
        }
    })
    $autoStartItem.Add_Click({
        if ($state.autoStartBusy) { return }
        $wantEnabled = -not $autoStartItem.Checked
        $action = if ($wantEnabled) { 'enable' } else { 'disable' }
        $state.autoStartBusy = $true
        $autoStartItem.Enabled = $false
        try {
            & $powerShell -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File $autoStartPath -Action $action 2>$null | Out-Null
            if ($LASTEXITCODE -ne 0) { throw "退出码 $LASTEXITCODE" }
            $autoStartItem.Checked = $wantEnabled
            if ($wantEnabled) { Notify-Tray '已开启开机自启：登录后将自动启动托盘和本地服务。' }
            else { Notify-Tray '已关闭开机自启。' }
        } catch {
            Notify-Tray ('设置开机自启失败：' + $_.Exception.Message)
        } finally {
            $state.autoStartBusy = $false
            $autoStartItem.Enabled = $true
        }
    })
    $tray.Add_DoubleClick({ Use-Hub '/' })
    $exitItem.Add_Click({ $ui.ExitThread() })

    $timer = New-Object Windows.Forms.Timer
    $timer.Interval = 250
    $timer.Add_Tick({
        try {
            if ($state.stopChild -and $state.stopChild.HasExited) {
                $stopCode = $state.stopChild.ExitCode
                $state.stopChild.Dispose()
                $state.stopChild = $null
                $state.stopping = $false
                $state.next = [DateTime]::MinValue
                if ($stopCode -eq 0) { Notify-Tray '本地服务已停止。' }
                else { Notify-Tray "停止服务失败（退出码 $stopCode）。" }
            }
            if ($state.child -and $state.child.HasExited) {
                $childCode = $state.child.ExitCode
                $state.child.Dispose()
                $state.child = $null
                $state.next = [DateTime]::MinValue
                if ($childCode -ne 0) {
                    $state.destination = $null
                    if ($state.service -ne 'running') { Set-TrayStatus 'offline' }
                }
            }
            if ($state.focusWork -and $state.focusWork.IsCompleted) {
                try {
                    $focusBody = $state.focusWork.GetAwaiter().GetResult() | ConvertFrom-Json
                    $pending = @($focusBody.pending)
                    if ($pending.Count -gt 0) {
                        $state.focusRequest = $pending[0]
                        $focusItem.Text = "打开待查看任务（$($pending.Count)）"
                        $focusItem.Visible = $true
                    } else {
                        $state.focusRequest = $null
                        $focusItem.Visible = $false
                    }
                } catch {}
                $state.focusWork.Dispose()
                $state.focusWork = $null
            }
            if ($state.work -and $state.work.IsCompleted) {
                $body = $null
                try { $body = $state.work.GetAwaiter().GetResult() | ConvertFrom-Json }
                catch {}
                $state.work.Dispose()
                $state.work = $null
                if (Test-OwnHealth $body) {
                    Set-TrayStatus 'running' $state.urls[$state.cursor] ([string]$body.version)
                    $state.urls = @()
                    $state.next = [DateTime]::UtcNow.AddSeconds(8)
                    if (!$state.focusWork) { $state.focusWork = $http.GetStringAsync($state.base + '/api/focus/pending') }
                } else {
                    $state.cursor++
                    if ($state.cursor -ge $state.urls.Count) {
                        Set-TrayStatus 'offline'
                        $state.urls = @()
                        $delay = if ($state.child) { 1 } else { 8 }
                        $state.next = [DateTime]::UtcNow.AddSeconds($delay)
                    }
                }
            }

            if (!$state.work -and [DateTime]::UtcNow -ge $state.next) {
                if (!$state.urls.Count) { $state.urls = @(Get-ProbeUrls); $state.cursor = 0 }
                $state.work = $http.GetStringAsync($state.urls[$state.cursor] + '/api/health')
            }
            if ($SmokeTest -and [DateTime]::UtcNow -ge $state.smokeUntil) { $ui.ExitThread() }
        } catch {
            if ($SmokeTest) { $state.error = $_.Exception.Message; $ui.ExitThread() }
        }
    })
    $timer.Start()
    if (!$NoAutoStart) { Use-Hub -StartOnly }
    [Windows.Forms.Application]::Run($ui)
    if ($SmokeTest) {
        if ($state.error) { throw $state.error }
        [ordered]@{ tray = $tray.Visible; brandIconLoaded = $ownsIcon; icon = $iconPath; root = $root; service = $state.service; url = $state.base; version = $state.version; autoStart = $autoStartItem.Checked; menu = @($menu.Items | ForEach-Object Text) } | ConvertTo-Json -Compress
    }
} finally {
    if ($timer) { $timer.Stop(); $timer.Dispose() }
    if ($tray) { $tray.Visible = $false; $tray.Dispose() }
    if ($menu) { $menu.Dispose() }
    if ($ui) { $ui.Dispose() }
    if ($http) { $http.Dispose() }
    if ($state -and $state.child) { $state.child.Dispose() }
    if ($icon -and $ownsIcon) { $icon.Dispose() }
    if ($ownsMutex) { $mutex.ReleaseMutex() }
    $mutex.Dispose()
}

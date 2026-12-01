param(
    [string]$Url = ""
)

$ErrorActionPreference = "Continue"
$HubRoot = Split-Path -Parent $PSScriptRoot
$logPath = Join-Path $HubRoot "logs\desktop-toast.log"
function Write-Log([string]$message) {
    $stamp = (Get-Date).ToString("yyyy-MM-dd HH:mm:ss")
    Add-Content -LiteralPath $logPath -Value "$stamp focus $message" -Encoding UTF8
}

Write-Log "url=$Url"
$taskId = ""
$target = ""
$notificationId = ""
if ($Url -match "task=([^&]+)") { $taskId = [Uri]::UnescapeDataString($Matches[1]) }
if ($Url -match "ntf=([^&]+)") { $notificationId = [Uri]::UnescapeDataString($Matches[1]) }
if ($Url -match "url=([^&]+)") { $target = [Uri]::UnescapeDataString($Matches[1]) }
if (-not $target) {
    Write-Log "no target url"
    exit 1
}
if (-not $notificationId -and $target -match "ntf=([^&]+)") {
    $notificationId = [Uri]::UnescapeDataString($Matches[1])
}

$focused = $false
try {
    $uri = [Uri]$target
    $base = $uri.GetLeftPart([UriPartial]::Authority)
    $payload = @{ task_id = $taskId; url = $target; notification_id = $notificationId } | ConvertTo-Json -Compress
    $response = Invoke-RestMethod -Uri "$base/api/focus" -Method Post `
        -Body ([Text.Encoding]::UTF8.GetBytes($payload)) `
        -ContentType "application/json; charset=utf-8" `
        -Headers @{ "X-ProjectHub" = "1" } -TimeoutSec 5
    $focused = [bool]$response.focused
    Write-Log "focus accepted=$focused task=$taskId request=$($response.request_id) duplicate=$($response.duplicate)"
} catch {
    Write-Log "focus failed: $($_.Exception.Message)"
}

Add-Type @"
using System;
using System.Runtime.InteropServices;
using System.Text;

public static class WinFocus {
    public delegate bool EnumWindowsProc(IntPtr hWnd, IntPtr lParam);
    [DllImport("user32.dll")] public static extern bool EnumWindows(EnumWindowsProc cb, IntPtr lParam);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] public static extern int GetWindowText(IntPtr hWnd, StringBuilder text, int count);
    [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr hWnd);
    [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr hWnd);
    [DllImport("user32.dll")] public static extern bool ShowWindowAsync(IntPtr hWnd, int cmd);
    [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint pid);
    [DllImport("user32.dll")] public static extern bool AttachThreadInput(uint idAttach, uint idAttachTo, bool attach);
    [DllImport("kernel32.dll")] public static extern uint GetCurrentThreadId();

    public static IntPtr Find(string needle) {
        IntPtr found = IntPtr.Zero;
        EnumWindows(delegate(IntPtr h, IntPtr l) {
            if (!IsWindowVisible(h)) return true;
            StringBuilder sb = new StringBuilder(512);
            GetWindowText(h, sb, 512);
            if (sb.ToString().IndexOf(needle, StringComparison.OrdinalIgnoreCase) >= 0) {
                found = h;
                return false;
            }
            return true;
        }, IntPtr.Zero);
        return found;
    }

    public static bool Activate(IntPtr h) {
        if (h == IntPtr.Zero) return false;
        ShowWindowAsync(h, 9);
        uint pid;
        uint targetThread = GetWindowThreadProcessId(h, out pid);
        uint current = GetCurrentThreadId();
        bool attached = AttachThreadInput(current, targetThread, true);
        bool ok = SetForegroundWindow(h);
        if (attached) AttachThreadInput(current, targetThread, false);
        return ok;
    }
}
"@

function Focus-BrowserWindow {
    try {
        $handle = [WinFocus]::Find("ProjectHub")
        Write-Log "handle=$handle"
        return [WinFocus]::Activate($handle)
    } catch {
        return $false
    }
}

if ($focused) {
    $activated = Focus-BrowserWindow
    Write-Log "activate=$activated"
}

if (-not $focused) {
    Start-Process $target
    Write-Log "opened $target"
}

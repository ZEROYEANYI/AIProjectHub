param(
    [Parameter(Mandatory = $true)][string]$Title,
    [Parameter(Mandatory = $true)][string]$Body,
    [string]$Url = "",
    [string]$LogPath = ""
)

$ErrorActionPreference = "Stop"
$Aumid = "ProjectHub.Desktop"

function Write-Log([string]$message) {
    if ($LogPath) {
        $stamp = (Get-Date).ToString("yyyy-MM-dd HH:mm:ss")
        Add-Content -LiteralPath $LogPath -Value "$stamp $message" -Encoding UTF8
    }
}

$launch = ""
if ($Url -and $Url.StartsWith("http")) {
    $taskId = ""
    if ($Url -match "#task=([^&]+)") { $taskId = [Uri]::UnescapeDataString($Matches[1]) }
    $encoded = [Uri]::EscapeDataString($Url)
    $launch = "projecthub://focus/?task=$taskId&url=$encoded"
}

[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
$template = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent(
    [Windows.UI.Notifications.ToastTemplateType]::ToastText02)
$nodes = $template.GetElementsByTagName("text")
$nodes.Item(0).AppendChild($template.CreateTextNode($Title)) | Out-Null
$nodes.Item(1).AppendChild($template.CreateTextNode($Body)) | Out-Null

if ($launch) {
    $toastNode = $template.GetElementsByTagName("toast").Item(0)
    $toastNode.SetAttribute("launch", $launch)
    $toastNode.SetAttribute("activationType", "protocol")
}

$toast = [Windows.UI.Notifications.ToastNotification]::new($template)
$notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($Aumid)
Write-Log "show aumid=$Aumid title=$Title"
$notifier.Show($toast)
Start-Sleep -Milliseconds 500
Write-Log "shown"

<#
.SYNOPSIS
    Register the Equistar dashboard to start automatically with Windows.

.DESCRIPTION
    Creates a Scheduled Task "EquistarDashboard" that runs run-forever.ps1 at
    system startup (no user logon needed), restarts it if the task itself
    fails, and never stops it on a time limit. Run once, from an elevated
    (Run as Administrator) PowerShell:

        powershell -ExecutionPolicy Bypass -File deploy\windows\install-autostart.ps1

    Remove with:  -Uninstall
#>
param(
    [string]$Python = "",
    [string]$TaskName = "EquistarDashboard",
    [switch]$Uninstall
)

$ErrorActionPreference = "Stop"

$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
if (-not (New-Object Security.Principal.WindowsPrincipal($identity)).IsInRole(
        [Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw "Run this script from an elevated PowerShell (Run as Administrator)."
}

if ($Uninstall) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    Write-Host "Removed scheduled task '$TaskName'."
    return
}

$Root = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$Supervisor = Join-Path $PSScriptRoot "run-forever.ps1"
if (-not $Python) { $Python = (Get-Command python -ErrorAction Stop).Source }
if (-not (Test-Path (Join-Path $Root ".env"))) {
    throw "Create $Root\.env first (copy .env.example and set DATABENTO_API_KEY)."
}

$action = New-ScheduledTaskAction -Execute "powershell.exe" -WorkingDirectory $Root `
    -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$Supervisor`" -Python `"$Python`""
$trigger = New-ScheduledTaskTrigger -AtStartup
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -RestartCount 999 `
    -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId $identity.Name -LogonType S4U -RunLevel Highest

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings `
    -Principal $principal -Description "Equistar Sentiment Tracker (auto-restarting)" -Force | Out-Null
Start-ScheduledTask -TaskName $TaskName
Write-Host "Installed and started '$TaskName'. It starts with Windows and restarts itself."
Write-Host "Logs: $Root\data\logs\  ·  Health: http://127.0.0.1:<PORT>/api/health"

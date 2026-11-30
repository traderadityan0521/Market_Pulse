<#
.SYNOPSIS
    Supervisor for the Equistar dashboard: keeps it running with no human input.

.DESCRIPTION
    * Starts app.py and restarts it whenever it exits (crash, error, update).
    * Liveness watchdog: polls /healthz; if the process stops answering for
      3 consecutive checks (a hang), it is killed and restarted.
    * Backoff between restarts (5 s doubling to 5 min) so a persistent fault
      does not spin the CPU; reset after 10 minutes of healthy running.
    * Writes its own log to data\logs\supervisor.log.

    Run directly (foreground) or let install-autostart.ps1 register it.
#>
param(
    [string]$Python = "python",
    [int]$Port = 0,
    [int]$CheckSeconds = 30
)

$ErrorActionPreference = "Stop"
$Root = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$LogDir = Join-Path $Root "data\logs"
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
$SupervisorLog = Join-Path $LogDir "supervisor.log"

function Write-Log([string]$Message) {
    $line = "{0} {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $Message
    Add-Content -Path $SupervisorLog -Value $line -Encoding utf8
    Write-Host $line
}

if ($Port -le 0) {
    # read PORT from .env when not given (default 8000)
    $Port = 8000
    $envFile = Join-Path $Root ".env"
    if (Test-Path $envFile) {
        $match = Select-String -Path $envFile -Pattern '^\s*PORT\s*=\s*(\d+)' | Select-Object -First 1
        if ($match) { $Port = [int]$match.Matches[0].Groups[1].Value }
    }
}
$HealthUrl = "http://127.0.0.1:$Port/healthz"
$delay = 5

while ($true) {
    Write-Log "starting dashboard (python=$Python, port=$Port)"
    $proc = Start-Process -FilePath $Python -ArgumentList @("-B", "app.py") -WorkingDirectory $Root `
        -NoNewWindow -PassThru
    $started = Get-Date
    $failures = 0
    Start-Sleep -Seconds 20   # startup grace

    while (-not $proc.HasExited) {
        try {
            $null = Invoke-WebRequest -Uri $HealthUrl -UseBasicParsing -TimeoutSec 10
            $failures = 0
        } catch {
            $failures++
            Write-Log "health check failed ($failures/3): $($_.Exception.Message)"
            if ($failures -ge 3) {
                Write-Log "dashboard is not responding - restarting it"
                try { Stop-Process -Id $proc.Id -Force -ErrorAction Stop } catch {}
                break
            }
        }
        Start-Sleep -Seconds $CheckSeconds
    }

    $proc.WaitForExit()
    $code = $proc.ExitCode
    $ranFor = (Get-Date) - $started
    Write-Log ("dashboard exited (code {0}) after {1:n0} s" -f $code, $ranFor.TotalSeconds)
    if ($ranFor.TotalMinutes -ge 10) { $delay = 5 }   # it had been healthy: reset backoff
    Write-Log "restarting in $delay s"
    Start-Sleep -Seconds $delay
    $delay = [Math]::Min($delay * 2, 300)
}

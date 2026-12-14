<#
.SYNOPSIS
    Register (or update) the daily contract-expiry alert task in Windows Task Scheduler.

.DESCRIPTION
    Runs the Django management command `send_contract_expiry_alerts` once a day in the
    configured business time zone (Asia/Dili), with catch-up after a missed start.

    The task only *schedules* the command. It becomes operational once:
      1. the pending migrations are applied to the database the app runs against, and
      2. this script has been run on the machine that should execute it.

    The computer must be powered on at the scheduled time (or catch-up must run on the
    next start). Alerts are never delivered while the machine is shut down.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\scripts\register_contract_expiry_task.ps1
#>

[CmdletBinding()]
param(
    [string]$TaskName = "AttendanceSystem-ContractExpiryAlerts",
    [string]$Time = "08:00",
    [switch]$Uninstall
)

$ErrorActionPreference = "Stop"

$ProjectDir = Split-Path -Parent $PSScriptRoot
$PythonCandidates = @(
    (Join-Path $ProjectDir ".venv\Scripts\python.exe"),
    "D:\company_projects\.venv-1\Scripts\python.exe"
)

$Python = $null
foreach ($candidate in $PythonCandidates) {
    if (Test-Path -LiteralPath $candidate) {
        $Python = $candidate
        break
    }
}
if (-not $Python) {
    $resolved = Get-Command python -ErrorAction SilentlyContinue
    if ($resolved) { $Python = $resolved.Source }
}
if (-not $Python) {
    throw "No Python interpreter found. Pass -PythonPath or install Python on this machine."
}

if ($Uninstall) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    Write-Host "Removed scheduled task '$TaskName' (if it existed)."
    return
}

$LogDir = Join-Path $ProjectDir "logs"
if (-not (Test-Path -LiteralPath $LogDir)) {
    New-Item -ItemType Directory -Path $LogDir | Out-Null
}
$LogFile = Join-Path $LogDir "contract_expiry_alerts.log"

# Run the command and append its stdout/stderr to the log file so a daily run is
# verifiable. cmd.exe performs the redirection (Task Scheduler runs a program, not a
# shell); the command itself still evaluates the date via business_today() (Asia/Dili).
$Command = '"{0}" manage.py send_contract_expiry_alerts' -f $Python
$Action = New-ScheduledTaskAction `
    -Execute "$env:SystemRoot\System32\cmd.exe" `
    -Argument ('/c "{0} >> "{1}" 2>&1"' -f $Command, $LogFile) `
    -WorkingDirectory $ProjectDir
$Trigger = New-ScheduledTaskTrigger -Daily -At $Time
$Settings = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable `
    -DontStopOnIdleEnd `
    -ExecutionTimeLimit (New-TimeSpan -Hours 1) `
    -MultipleInstances IgnoreNew

Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Settings $Settings `
    -Description "Daily contract-expiry in-app notifications for the Attendance System (Asia/Dili)." `
    -Force | Out-Null

Write-Host "Registered scheduled task '$TaskName'."
Write-Host "  Interpreter : $Python"
Write-Host "  Working dir : $ProjectDir"
Write-Host "  Command     : manage.py send_contract_expiry_alerts"
Write-Host "  Runs daily at $Time with catch-up (StartWhenAvailable) enabled."
Write-Host "  Console log : $LogFile (redirect the task's stdout/stderr there if needed)."
Write-Host ""
Write-Host "Reminder: apply the pending migrations first; the task fails until they are applied."
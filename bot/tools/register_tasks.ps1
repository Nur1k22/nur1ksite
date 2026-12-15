# Registers two Task Scheduler jobs for the current user: "Quiz Bot" and "Quiz Bot Backup".
# ASCII only: Windows PowerShell 5.1 breaks non-ASCII text in files without BOM.
$ErrorActionPreference = 'Stop'

$botDir = Split-Path -Parent $PSScriptRoot
$python = & python -c "import sys; print(sys.executable)"
$pythonw = Join-Path (Split-Path -Parent $python) 'pythonw.exe'
if (-not (Test-Path $pythonw)) { throw "pythonw.exe not found next to $python" }

$user = "$env:USERDOMAIN\$env:USERNAME"
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero)

# Bot: start at logon, then check every 5 minutes (a running instance is not duplicated)
$atLogon = New-ScheduledTaskTrigger -AtLogOn -User $user
$every5 = New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 5)
$run = New-ScheduledTaskAction -Execute $pythonw -Argument 'run_bot.pyw' -WorkingDirectory $botDir
Register-ScheduledTask -TaskName 'Quiz Bot' -Action $run -Trigger $atLogon, $every5 `
    -Principal $principal -Settings $settings -Force | Out-Null

# Backup: every day at 04:30
$daily = New-ScheduledTaskTrigger -Daily -At '04:30'
$copy = New-ScheduledTaskAction -Execute $pythonw -Argument 'tools\backup.py' -WorkingDirectory $botDir
Register-ScheduledTask -TaskName 'Quiz Bot Backup' -Action $copy -Trigger $daily `
    -Principal $principal -Settings $settings -Force | Out-Null

Write-Output "Registered with $pythonw"

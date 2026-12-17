# Registers one Windows scheduled task per upcoming event in config\events.yaml.
# Each task wakes the PC (WakeToRun) at T-35 min and runs: python -m ect.run_event <id>
#
# Usage (from the project folder):
#   powershell -ExecutionPolicy Bypass -File scripts\schedule_events.ps1            # register
#   powershell -ExecutionPolicy Bypass -File scripts\schedule_events.ps1 -List      # show only
#   powershell -ExecutionPolicy Bypass -File scripts\schedule_events.ps1 -Remove    # delete ECT_* tasks
#   ... -TestInMinutes 5   # one-off wake test: a task that fires in 5 min and only writes a log
#
# Tasks run as the current user while logged in (screen may be locked). Do not sign out.
param([switch]$List, [switch]$Remove, [int]$TestInMinutes = 0)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$py = Join-Path $root '.venv\Scripts\python.exe'

if ($Remove) {
    Get-ScheduledTask -TaskName 'ECT_*' -ErrorAction SilentlyContinue | Unregister-ScheduledTask -Confirm:$false
    Write-Output 'Removed ECT_* tasks.'
    return
}

# Wake timers must be allowed by the active power plan (AC and battery).
$wake = powercfg /query SCHEME_CURRENT SUB_SLEEP RTCWAKE 2>$null
if ($wake -match 'Current AC Power Setting Index: 0x00000000') {
    Write-Warning 'Wake timers are DISABLED on AC power. Enabling for the current plan...'
    powercfg /setacvalueindex SCHEME_CURRENT SUB_SLEEP RTCWAKE 1
    powercfg /setactive SCHEME_CURRENT
}

$settings = New-ScheduledTaskSettingsSet -WakeToRun -StartWhenAvailable -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours 4) -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited

if ($TestInMinutes -gt 0) {
    $at = (Get-Date).AddMinutes($TestInMinutes)
    $log = Join-Path $root 'data\wake_test.log'
    $action = New-ScheduledTaskAction -Execute 'powershell.exe' `
        -Argument "-NoProfile -Command `"New-Item -Force -ItemType Directory '$root\data' | Out-Null; Add-Content '$log' ('woke at ' + (Get-Date))`""
    Register-ScheduledTask -TaskName 'ECT_wake_test' -Action $action -Trigger (New-ScheduledTaskTrigger -Once -At $at) `
        -Settings $settings -Principal $principal -Force | Out-Null
    Write-Output "Wake test fires at $at. Put the PC to sleep now; afterwards check $log"
    return
}

$events = & $py -m ect.schedule --json | ConvertFrom-Json
if (-not $events) { Write-Output 'No upcoming events.'; return }

foreach ($e in $events) {
    Write-Output ("{0,-28} fires {1}  | call {2}" -f $e.id, $e.fire_local, $e.start)
    if ($List) { continue }
    $action = New-ScheduledTaskAction -Execute $e.python -Argument $e.args -WorkingDirectory $e.workdir
    $trigger = New-ScheduledTaskTrigger -Once -At ([datetime]$e.fire_local)
    Register-ScheduledTask -TaskName $e.task_name -Action $action -Trigger $trigger -Settings $settings `
        -Principal $principal -Description $e.title -Force | Out-Null
}
if (-not $List) { Write-Output 'Registered. Check: Get-ScheduledTask -TaskName ECT_* | Get-ScheduledTaskInfo' }

#!/usr/bin/env bash
# (Re)register the winbench-agent Scheduled Task in the bench VM with its two triggers: at logon and every minute
# (MultipleInstances=IgnoreNew), so an agent that crashed or was taskkilled is back within a minute.
# Same definition as section 9 of agent/install/setup-vm.ps1; runs through the QEMU guest agent, no tunnel needed.
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
# shellcheck source=guestlib.sh
source "$REPO/scripts/guestlib.sh"
guest_ps '$WbHome = "C:\ProgramData\winbench"; $AgentUser = "admin"
$pythonw = "C:\Program Files\Python312\pythonw.exe"
$action = New-ScheduledTaskAction -Execute $pythonw -Argument "-m winbench_agent" -WorkingDirectory (Join-Path $WbHome "agent")
$atLogon = New-ScheduledTaskTrigger -AtLogOn -User $AgentUser
$everyMinute = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 1)
$principal = New-ScheduledTaskPrincipal -UserId $AgentUser -LogonType Interactive -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew -StartWhenAvailable
Unregister-ScheduledTask -TaskName "winbench-agent" -Confirm:$false -ErrorAction SilentlyContinue
Register-ScheduledTask -TaskName "winbench-agent" -Action $action -Trigger @($atLogon, $everyMinute) -Principal $principal -Settings $settings | Out-Null
Start-ScheduledTask -TaskName "winbench-agent"
Start-Sleep 5
$t = Get-ScheduledTask winbench-agent
"state: $($t.State)"
$t.Triggers | ForEach-Object { "trigger: " + $_.CimClass.CimClassName + " repeat=" + $_.Repetition.Interval }
try { "health: " + (Invoke-WebRequest -UseBasicParsing http://127.0.0.1:8765/health -TimeoutSec 5).Content } catch { "health: not yet ($($_.Exception.Message))" }' 120

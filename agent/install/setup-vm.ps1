# winbench VM preparation. Idempotent. Runs as SYSTEM through the QEMU guest agent.
# Installs Python + packages, Sysinternals, WER dumps, power settings, the agent task and firewall rule.
param(
    [string]$WbHome = 'C:\ProgramData\winbench',
    [string]$PythonVersion = '3.12.10',
    [string]$AgentUser = 'admin',
    # who may reach the agent's port: the VM's own network (the Proxmox host's tunnel endpoint sits on it)
    [string]$AllowFrom = 'LocalSubnet'
)
$ErrorActionPreference = 'Continue'
$ProgressPreference = 'SilentlyContinue'
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
$log = Join-Path $WbHome 'setup.log'
function Log($m) { $line = "[{0}] {1}" -f (Get-Date -Format 'HH:mm:ss'), $m; $line | Tee-Object -FilePath $log -Append }
function Set-Reg($path, $name, $value, $type = 'DWord') {
    if (-not (Test-Path $path)) { New-Item -Path $path -Force | Out-Null }
    New-ItemProperty -Path $path -Name $name -Value $value -PropertyType $type -Force | Out-Null
}

foreach ($d in @($WbHome, 'C:\bench', 'C:\dumps', 'C:\symbols', 'C:\tools')) { New-Item -ItemType Directory -Force -Path $d | Out-Null }
Log "setup start (home=$WbHome)"

# 1. Python
$py = 'C:\Program Files\Python312\python.exe'
if (-not (Test-Path $py)) {
    $exe = "C:\tools\python-$PythonVersion-amd64.exe"
    Log "downloading Python $PythonVersion"
    Invoke-WebRequest "https://www.python.org/ftp/python/$PythonVersion/python-$PythonVersion-amd64.exe" -OutFile $exe
    Log "installing Python"
    $p = Start-Process $exe -ArgumentList '/quiet','InstallAllUsers=1','PrependPath=1','Include_test=0','Include_launcher=0','Include_doc=0' -Wait -PassThru
    Log "python installer exit $($p.ExitCode)"
}
Log ("python: " + (& $py --version 2>&1))

# 1b. Visual C++ runtime (win32ui / mfc140u.dll need msvcp140.dll)
if (-not (Test-Path 'C:\Windows\System32\msvcp140.dll') -or -not (Test-Path 'C:\Windows\System32\mfc140u.dll')) {
    Log "installing VC++ redistributable"
    Invoke-WebRequest 'https://aka.ms/vc14/vc_redist.x64.exe' -OutFile 'C:\tools\vc_redist.x64.exe'
    $p = Start-Process 'C:\tools\vc_redist.x64.exe' -ArgumentList '/install','/quiet','/norestart' -Wait -PassThru
    Log "vc_redist exit $($p.ExitCode)"
}

# 2. pip packages
$pkgs = @('pip','pywinauto','comtypes','pywin32','psutil','mss','Pillow','winrt-runtime','winrt-Windows.Media.Ocr','winrt-Windows.Graphics.Imaging','winrt-Windows.Storage.Streams','winrt-Windows.Foundation','winrt-Windows.Globalization')
Log "pip install"
& $py -m pip install --quiet --upgrade --disable-pip-version-check --no-warn-script-location @pkgs 2>&1 | Select-Object -Last 3 | ForEach-Object { Log $_ }
$post = 'C:\Program Files\Python312\Scripts\pywin32_postinstall.py'
if (Test-Path $post) { & $py $post -install -silent 2>&1 | Select-Object -Last 1 | ForEach-Object { Log "pywin32: $_" } }
& $py -c "import win32ui, pywinauto, mss, PIL, psutil, winrt.windows.media.ocr; print('imports ok')" 2>&1 | Select-Object -Last 1 | ForEach-Object { Log $_ }

# 3. Sysinternals
if (-not (Test-Path 'C:\tools\sysinternals\procdump.exe')) {
    Log "downloading Sysinternals Suite"
    Invoke-WebRequest 'https://download.sysinternals.com/files/SysinternalsSuite.zip' -OutFile 'C:\tools\SysinternalsSuite.zip'
    Expand-Archive 'C:\tools\SysinternalsSuite.zip' -DestinationPath 'C:\tools\sysinternals' -Force
    Remove-Item 'C:\tools\SysinternalsSuite.zip' -Force
}
Set-Reg 'HKLM:\SOFTWARE\Sysinternals' 'EulaAccepted' 1
Log ("sysinternals: " + (Test-Path 'C:\tools\sysinternals\procdump.exe'))

# 4. PATH and symbol path (machine)
$path = [Environment]::GetEnvironmentVariable('Path', 'Machine')
foreach ($add in @('C:\tools\sysinternals', 'C:\Program Files (x86)\Windows Kits\10\Debuggers\x64')) {
    if ($path -notlike "*$add*") { $path = "$path;$add" }
}
[Environment]::SetEnvironmentVariable('Path', $path, 'Machine')
[Environment]::SetEnvironmentVariable('_NT_SYMBOL_PATH', 'srv*C:\symbols*https://msdl.microsoft.com/download/symbols', 'Machine')

# 5. WER local dumps, no crash dialogs
$wer = 'HKLM:\SOFTWARE\Microsoft\Windows\Windows Error Reporting'
Set-Reg "$wer\LocalDumps" 'DumpFolder' 'C:\dumps' 'ExpandString'
Set-Reg "$wer\LocalDumps" 'DumpType' 2
Set-Reg "$wer\LocalDumps" 'DumpCount' 10
Set-Reg $wer 'DontShowUI' 1
Set-Reg $wer 'Disabled' 0

# 6. Power, lock screen, updates
powercfg /change monitor-timeout-ac 0 | Out-Null
powercfg /change standby-timeout-ac 0 | Out-Null
powercfg /change hibernate-timeout-ac 0 | Out-Null
powercfg /h off | Out-Null
Set-Reg 'HKLM:\SOFTWARE\Policies\Microsoft\Windows\Personalization' 'NoLockScreen' 1
Set-Reg 'HKLM:\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate\AU' 'AUOptions' 2
Set-Reg 'HKLM:\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate\AU' 'NoAutoRebootWithLoggedOnUsers' 1

# 7. Token ACL
$token = Join-Path $WbHome 'token'
if (Test-Path $token) { icacls $token /inheritance:r /grant:r 'SYSTEM:(R)' 'Administrators:(R)' | Out-Null }

# 8. Firewall
if (-not (Get-NetFirewallRule -DisplayName 'winbench-agent' -ErrorAction SilentlyContinue)) {
    New-NetFirewallRule -DisplayName 'winbench-agent' -Direction Inbound -Protocol TCP -LocalPort 8765 -RemoteAddress $AllowFrom -Action Allow -Profile Any | Out-Null
}

# 9. Scheduled task: agent in the admin desktop session, elevated, supervised.
# Two triggers: at logon (immediate) and every minute for ever (a dead agent, crashed or taskkilled, is back within
# a minute). MultipleInstances=IgnoreNew keeps a single instance while one runs. "RestartCount" alone does not do
# this: Task Scheduler only restarts a task whose *launch* failed, never one whose process exited.
$pythonw = 'C:\Program Files\Python312\pythonw.exe'
$action = New-ScheduledTaskAction -Execute $pythonw -Argument '-m winbench_agent' -WorkingDirectory (Join-Path $WbHome 'agent')
$atLogon = New-ScheduledTaskTrigger -AtLogOn -User $AgentUser
$everyMinute = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 1)
$principal = New-ScheduledTaskPrincipal -UserId $AgentUser -LogonType Interactive -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew -StartWhenAvailable
Unregister-ScheduledTask -TaskName 'winbench-agent' -Confirm:$false -ErrorAction SilentlyContinue
Register-ScheduledTask -TaskName 'winbench-agent' -Action $action -Trigger @($atLogon, $everyMinute) -Principal $principal -Settings $settings | Out-Null
Start-ScheduledTask -TaskName 'winbench-agent'
Start-Sleep 4
$task = Get-ScheduledTask -TaskName 'winbench-agent'
Log "task state: $($task.State)"
try { Log ("health: " + (Invoke-WebRequest -UseBasicParsing http://127.0.0.1:8765/health -TimeoutSec 5).Content) } catch { Log "health: not yet ($($_.Exception.Message))" }
Log "setup done"

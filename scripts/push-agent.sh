#!/usr/bin/env bash
# Push updated agent code into the bench VM and restart the agent task (guest agent path, no tunnel needed).
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
# shellcheck source=guestlib.sh
source "$REPO/scripts/guestlib.sh"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
(cd "$REPO/agent" && zip -qr "$TMP/agent.zip" winbench_agent -x '*__pycache__*' -x '*.pyc')
guest_put "$TMP/agent.zip" 'C:\ProgramData\winbench\agent.zip' >/dev/null
guest_ps "Stop-ScheduledTask -TaskName winbench-agent -ErrorAction SilentlyContinue; Get-Process pythonw -ErrorAction SilentlyContinue | Where-Object { \$_.Path -like '*Python312*' } | Stop-Process -Force -ErrorAction SilentlyContinue; Start-Sleep 1; Remove-Item -Recurse -Force C:\ProgramData\winbench\agent\winbench_agent -ErrorAction SilentlyContinue; Expand-Archive -Force C:\ProgramData\winbench\agent.zip C:\ProgramData\winbench\agent; Start-ScheduledTask -TaskName winbench-agent; Start-Sleep 4; (Get-ScheduledTask winbench-agent).State; try { (Invoke-WebRequest -UseBasicParsing http://127.0.0.1:8765/health -TimeoutSec 5).Content } catch { 'health: ' + \$_.Exception.Message }" 120
echo
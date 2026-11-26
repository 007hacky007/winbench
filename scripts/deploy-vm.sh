#!/usr/bin/env bash
# First deploy of the winbench agent into the bench VM: agent code, token, setup script, then run setup.
# Uses the QEMU guest agent through root ssh to the Proxmox host (no network path into the VM needed).
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
# shellcheck source=guestlib.sh
source "$REPO/scripts/guestlib.sh"
TOKEN="$HOME/.config/winbench/token"
[[ -s "$TOKEN" ]] || { echo "missing $TOKEN (run scripts/install-mac.sh)" >&2; exit 1; }

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
(cd "$REPO/agent" && zip -qr "$TMP/agent.zip" winbench_agent -x '*__pycache__*' -x '*.pyc')
echo "agent.zip: $(wc -c <"$TMP/agent.zip") bytes"

echo "uploading agent.zip";     guest_put "$TMP/agent.zip" 'C:\ProgramData\winbench\agent.zip'; echo
echo "uploading token";         guest_put "$TOKEN" 'C:\ProgramData\winbench\token'; echo
echo "uploading setup-vm.ps1";  guest_put "$REPO/agent/install/setup-vm.ps1" 'C:\ProgramData\winbench\setup-vm.ps1'; echo

echo "unpacking agent"
guest_ps "Expand-Archive -Force C:\ProgramData\winbench\agent.zip C:\ProgramData\winbench\agent; Get-ChildItem C:\ProgramData\winbench\agent\winbench_agent | Measure-Object | Select-Object -ExpandProperty Count" 60

echo "running setup-vm.ps1 (several minutes)"
wb_require WINBENCH_VM_NET
guest_ps "& 'C:/ProgramData/winbench/setup-vm.ps1' -AllowFrom '$WINBENCH_VM_NET'" 1800

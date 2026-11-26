# shellcheck shell=bash
# Helpers for talking to the bench VM through the QEMU guest agent (your normal root ssh to the Proxmox host).
# shellcheck source=config.sh
source "$(dirname "${BASH_SOURCE[0]}")/config.sh"
wb_require WINBENCH_PVE_HOST WINBENCH_VMID
PVE_HOST="$WINBENCH_PVE_HOST"
VMID="$WINBENCH_VMID"

# guest_put <local-file> <remote-windows-path>  (base64 over guest-exec stdin; fine up to ~1 MB)
guest_put() {
  local src="$1" dst="$2"
  base64 <"$src" | tr -d '\n' | ssh "$PVE_HOST" "qm guest exec $VMID --pass-stdin 1 --timeout 120 -- powershell -NoProfile -NonInteractive -Command \"\\\$b=[Console]::In.ReadToEnd(); New-Item -ItemType Directory -Force -Path (Split-Path '$dst') | Out-Null; [IO.File]::WriteAllBytes('$dst',[Convert]::FromBase64String(\\\$b)); (Get-Item '$dst').Length\"" \
    | python3 -c 'import json,sys; d=json.load(sys.stdin); sys.stdout.write(d.get("out-data","")); sys.stderr.write(d.get("err-data","")); sys.exit(d.get("exitcode",1))'
}

# guest_ps <powershell-command> [timeout]   prints stdout, returns the guest exit code
guest_ps() {
  local cmd="$1" to="${2:-300}"
  local enc
  enc=$(printf '%s' "$cmd" | iconv -f UTF-8 -t UTF-16LE | base64 | tr -d '\n')
  ssh "$PVE_HOST" "qm guest exec $VMID --timeout $to -- powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -EncodedCommand $enc" \
    | python3 -c 'import json,sys; d=json.load(sys.stdin); sys.stdout.write(d.get("out-data","")); e=d.get("err-data",""); sys.stderr.write(e if "CLIXML" not in e else ""); sys.exit(d.get("exitcode",1))'
}

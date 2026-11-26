#!/usr/bin/env bash
# Install the winbench host gate on the Proxmox host (uses your normal root ssh). Settings: winbench.conf.
# Usage: scripts/install-host.sh [--fence]
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
# shellcheck source=config.sh
source "$REPO/scripts/config.sh"
wb_require WINBENCH_PVE_HOST WINBENCH_VMID WINBENCH_VM_IP
HOST="$WINBENCH_PVE_HOST"
VMID="$WINBENCH_VMID"
PUB="$WINBENCH_GATE_KEY.pub"
GATE="$WINBENCH_GATE_BIN"
[[ -f "$PUB" ]] || { echo "missing $PUB, run scripts/install-mac.sh first" >&2; exit 1; }
[[ "$GATE" =~ ^/[A-Za-z0-9_./-]+$ ]] || { echo "WINBENCH_GATE_BIN must be an absolute path" >&2; exit 1; }

if [[ "${1:-}" == "--fence" ]]; then
  wb_require WINBENCH_VM_NET WINBENCH_VM_BRIDGE
  TMP="$(mktemp -d)"
  trap 'rm -rf "$TMP"' EXIT
  sed -e "s|@VMID@|$VMID|g" -e "s|@TAP@|tap${VMID}i0|g" -e "s|@BRIDGE@|$WINBENCH_VM_BRIDGE|g" \
      -e "s|@VM_IP@|$WINBENCH_VM_IP|g" -e "s|@VM_NET@|$WINBENCH_VM_NET|g" \
      "$REPO/host/winbench-fence.nft.in" >"$TMP/winbench-fence.nft"
  # Fence = host nftables rule (own table). The PVE per-VM firewall stays off: its extra bridge hop
  # breaks the host's nft masquerade for this VM (conntrack binds "no NAT" before routing).
  scp -q "$TMP/winbench-fence.nft" "$HOST:/etc/nftables.d/winbench-fence.nft"
  scp -q "$REPO/host/vm.fw" "$HOST:/etc/pve/firewall/$VMID.fw"
  ssh "$HOST" VMID="$VMID" BRIDGE="$WINBENCH_VM_BRIDGE" bash -s <<'REMOTE'
set -e
grep -q 'nftables.d' /etc/nftables.conf || echo 'WARNING: /etc/nftables.conf does not include /etc/nftables.d/*.nft; add: include "/etc/nftables.d/*.nft"' >&2
nft -c -f /etc/nftables.d/winbench-fence.nft
nft list table inet winbench >/dev/null 2>&1 && nft delete table inet winbench
nft list table bridge winbench >/dev/null 2>&1 && nft delete table bridge winbench
nft -f /etc/nftables.d/winbench-fence.nft
systemctl is-enabled nftables >/dev/null 2>&1 || echo 'WARNING: nftables.service is not enabled; the fence would not survive a host reboot' >&2
mac=$(qm config "$VMID" | sed -n 's/^net0: virtio=\([^,]*\),.*/\1/p')
qm set "$VMID" --net0 "virtio=$mac,bridge=$BRIDGE"
pve-firewall restart >/dev/null 2>&1 || true
echo "--- nft tables"; nft list table bridge winbench; nft list table inet winbench
echo "--- net0"; qm config "$VMID" | grep '^net0'
REMOTE
  echo "fence applied (host nftables, per-VM firewall off)"
  exit 0
fi

CONF="WINBENCH_VMID=$VMID
WINBENCH_VM_IP=$WINBENCH_VM_IP
WINBENCH_AGENT_PORT=$WINBENCH_AGENT_PORT"
scp -q "$REPO/host/winbench_gate.py" "$HOST:$GATE"
# restrict = no pty/agent/X11/user-rc; port-forwarding re-enabled but pinned: local forwards (-L) only to the agent,
# remote forwards (-R) only to loopback port 1, which nothing uses. (permitlisten has no "none" value in
# authorized_keys; an invalid option makes sshd ignore the whole line, so keep this syntax exact.)
KEYLINE="restrict,port-forwarding,permitopen=\"$WINBENCH_VM_IP:$WINBENCH_AGENT_PORT\",permitlisten=\"127.0.0.1:1\",command=\"$GATE\" $(cat "$PUB")"
ssh "$HOST" "printf '%s\n' '$CONF' >/etc/winbench-gate.conf; chmod 644 /etc/winbench-gate.conf; chmod 755 '$GATE'; touch /var/log/winbench-gate.log; sed -i '/ winbench\$/d' /root/.ssh/authorized_keys; printf '%s\n' '$KEYLINE' >> /root/.ssh/authorized_keys; grep -c ' winbench\$' /root/.ssh/authorized_keys"
echo "gate installed at $GATE (key line replaced)"

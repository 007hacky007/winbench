#!/usr/bin/env bash
# rpc.sh <method> [json-params]  - call the agent's /rpc and print the JSON reply.
# Default path: through the SSH tunnel on 127.0.0.1:18765. RPC_VIA=host runs curl on the Proxmox host instead.
set -euo pipefail
# shellcheck source=config.sh
source "$(dirname "$0")/config.sh"
TOKEN="$(cat "$HOME/.config/winbench/token")"
METHOD="$1"; PARAMS="${2:-{\}}"
BODY=$(python3 -c 'import json,sys; print(json.dumps({"method": sys.argv[1], "params": json.loads(sys.argv[2])}))' "$METHOD" "$PARAMS")
if [[ "${RPC_VIA:-tunnel}" == "host" ]]; then
  wb_require WINBENCH_PVE_HOST WINBENCH_VM_IP
  printf '%s' "$BODY" | ssh "$WINBENCH_PVE_HOST" "curl -s -m ${RPC_TIMEOUT:-300} -H 'Authorization: Bearer $TOKEN' -H 'Content-Type: application/json' --data-binary @- http://$WINBENCH_VM_IP:$WINBENCH_AGENT_PORT/rpc"
else
  curl -s -m "${RPC_TIMEOUT:-300}" -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' --data-binary "$BODY" "http://127.0.0.1:$WINBENCH_TUNNEL_PORT/rpc"
fi
echo
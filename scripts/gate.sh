#!/usr/bin/env bash
# gate.sh <op> [args]  - call the host gate exactly as the MCP server does (restricted key only, no ssh config/agent).
# Ops: status | start | stop | shutdown | reset | agent-ping | agent-start | snapshots | snapshot <name> | rollback <name> |
#      delsnapshot <name> | screenshot | sendkey <qcode>... | lease status|acquire|beat|release|steal ...
set -euo pipefail
# shellcheck source=config.sh
source "$(dirname "$0")/config.sh"
wb_require WINBENCH_PVE_HOST
KEY="$WINBENCH_GATE_KEY"
HOST="${WINBENCH_GATE_HOST:-$WINBENCH_PVE_HOST}"
exec ssh -F /dev/null -o BatchMode=yes -o IdentitiesOnly=yes -o IdentityAgent=none -o ConnectTimeout=10 -i "$KEY" "$HOST" "$@"

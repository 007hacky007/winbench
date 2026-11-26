#!/usr/bin/env bash
# Mac-side setup for winbench: ssh key, token, server venv, MCP registration with pi and Claude Code.
# Usage: scripts/install-mac.sh [--no-pi] [--no-claude]
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
if [[ ! -f "$REPO/winbench.conf" && -z "${WINBENCH_CONFIG:-}" && ! -f "$HOME/.config/winbench/winbench.conf" ]]; then
  cp "$REPO/winbench.conf.example" "$REPO/winbench.conf"
  echo "created $REPO/winbench.conf from the example: fill in your Proxmox host and VM, then run this again" >&2
  exit 1
fi
# shellcheck source=config.sh
source "$REPO/scripts/config.sh"
wb_require WINBENCH_PVE_HOST WINBENCH_VMID WINBENCH_VM_IP
KEY="$WINBENCH_GATE_KEY"
CFG="$HOME/.ssh/config"
TOKEN="$HOME/.config/winbench/token"
NO_PI=0
NO_CLAUDE=0
for arg in "$@"; do
  case "$arg" in
    --no-pi) NO_PI=1 ;;
    --no-claude) NO_CLAUDE=1 ;;
    *) echo "unknown option $arg" >&2; exit 2 ;;
  esac
done

if [[ ! -f "$KEY" ]]; then
  ssh-keygen -t ed25519 -N "" -C winbench -f "$KEY" >/dev/null
  echo "created $KEY"
fi

# No ssh config alias on purpose: the MCP server runs ssh with -F /dev/null, IdentitiesOnly and no agent,
# so only the gate key is ever offered. (An alias would inherit IdentityFile/agent keys from `Host *`
# and could authenticate with an unrestricted root key instead.)

mkdir -p "$HOME/.config/winbench" "$HOME/winbench/shots" "$HOME/winbench/dumps"
if [[ ! -s "$TOKEN" ]]; then
  umask 077
  openssl rand -hex 32 >"$TOKEN"
  chmod 600 "$TOKEN"
  echo "created $TOKEN"
fi

[[ -x "$REPO/server/.venv/bin/python" ]] || uv venv -q "$REPO/server/.venv"
uv pip install -q --python "$REPO/server/.venv/bin/python" -e "$REPO/server"
echo "server venv ready: $REPO/server/.venv"

if [[ $NO_PI -eq 0 ]]; then
  pi mcp remove winbench >/dev/null 2>&1 || true
  pi mcp add winbench -- "$REPO/server/.venv/bin/python" -m winbench
  echo "registered MCP server 'winbench' with pi"
fi

# Claude Code: user scope (every project), image mode on (Claude can see screenshots; text-only models cannot),
# 300 s per-call timeout (milliseconds here) so long run/wait_for/dbg_cmd calls finish before the client gives up.
if [[ $NO_CLAUDE -eq 0 ]] && command -v claude >/dev/null 2>&1; then
  claude mcp remove -s user winbench >/dev/null 2>&1 || true
  claude mcp add-json -s user winbench "$(printf '{"type":"stdio","command":"%s","args":["-m","winbench"],"env":{"WINBENCH_IMAGES":"1"},"timeout":300000}' "$REPO/server/.venv/bin/python")"
  echo "registered MCP server 'winbench' with Claude Code (user scope)"
fi

echo
echo "public key for the host gate:"
cat "$KEY.pub"

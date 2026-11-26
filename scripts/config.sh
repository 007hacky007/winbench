# shellcheck shell=bash
# Load winbench.conf (see winbench.conf.example) for the scripts. Environment variables set by the caller win.
_WB_REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
_WB_CONF="${WINBENCH_CONFIG:-}"
if [[ -z "$_WB_CONF" ]]; then
  for c in "$_WB_REPO/winbench.conf" "$HOME/.config/winbench/winbench.conf"; do
    [[ -f "$c" ]] && { _WB_CONF="$c"; break; }
  done
fi
if [[ -n "$_WB_CONF" && -f "$_WB_CONF" ]]; then
  _wb_saved_env="$(export -p | grep -E '^declare -x WINBENCH_' || true)"
  # shellcheck disable=SC1090
  source "$_WB_CONF"
  eval "$_wb_saved_env"  # caller's environment overrides the file
fi
WINBENCH_VM_BRIDGE="${WINBENCH_VM_BRIDGE:-vmbr0}"
WINBENCH_GATE_KEY="${WINBENCH_GATE_KEY:-$HOME/.ssh/winbench_gate}"
WINBENCH_GATE_KEY="${WINBENCH_GATE_KEY/#\~/$HOME}"
WINBENCH_GATE_BIN="${WINBENCH_GATE_BIN:-/usr/local/sbin/winbench-gate}"
WINBENCH_AGENT_PORT="${WINBENCH_AGENT_PORT:-8765}"
WINBENCH_TUNNEL_PORT="${WINBENCH_TUNNEL_PORT:-18765}"

# wb_require VAR... : stop with a pointer to the config file when a setting is missing
wb_require() {
  local v missing=()
  for v in "$@"; do [[ -n "${!v:-}" ]] || missing+=("$v"); done
  if ((${#missing[@]})); then
    echo "winbench is not configured: set ${missing[*]} in ${_WB_CONF:-$_WB_REPO/winbench.conf} (copy winbench.conf.example)" >&2
    exit 1
  fi
}

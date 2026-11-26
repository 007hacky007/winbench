#!/usr/bin/env bash
# Prove that a process stopped in the debugger no longer wedges the desktop worker:
# start Notepad, attach cdb (which freezes it), then list_windows must answer at once and mark the window
# "[stopped in debugger sN]", screen_describe on it must be refused (StoppedInDebugger), and after dbg_close
# (detach) screen_describe must work again. Runs through the SSH tunnel (scripts/rpc.sh); needs the new agent.
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
rpc() { RPC_TIMEOUT="${3:-60}" bash "$REPO/scripts/rpc.sh" "$1" "${2:-{\}}"; }
# eval here only runs the literal expressions written in this script over the agent's JSON reply (test helper, no outside input)
field() { python3 -c 'import json,sys; d=json.load(sys.stdin); print(eval(sys.argv[1], {"d": d, "r": d.get("result")}))' "$1"; }
fail() { echo "FAIL: $*" >&2; exit 1; }

echo "1. start notepad"
rpc start '{"path":"notepad.exe"}' | field 'r' >/dev/null
sleep 3
PID=$(rpc list_windows | field '[w["pid"] for w in r if "notepad" in w["title"].lower()][0]')
echo "   notepad pid $PID"

echo "2. attach cdb (freezes it)"
SID=$(rpc dbg_open "{\"target\":$PID,\"timeout\":60}" '' 120 | field 'r["session"]')
echo "   session $SID"

echo "3. list_windows while frozen"
T0=$(date +%s)
OUT=$(rpc list_windows)
DT=$(( $(date +%s) - T0 ))
echo "$OUT" | field '[ (w["title"], w["stopped"]) for w in r if w["pid"] == '"$PID"' ]'
[ "$DT" -le 5 ] || fail "list_windows took ${DT}s"
echo "$OUT" | field '[w["stopped"] for w in r if w["pid"] == '"$PID"'][0] == "'"$SID"'"' | grep -q True || fail "window not marked stopped"

echo "4. screen_describe on the frozen window must be refused"
R=$(rpc screen_describe '{"window":"Notepad"}' 60)
echo "$R" | head -c 300; echo
echo "$R" | field 'd["ok"] is False and d["type"] == "StoppedInDebugger"' | grep -q True || fail "not refused as StoppedInDebugger"

echo "5. detach, then screen_describe works"
rpc dbg_close "{\"session\":\"$SID\",\"detach\":true}" '' 60 | head -c 200; echo
sleep 1
rpc screen_describe '{"window":"Notepad","max_nodes":20}' 120 | field 'd["ok"] and r.splitlines()[0]'

echo "6. clean up"
rpc kill "{\"target\":$PID}" | head -c 120; echo
echo "health: $(curl -s -m 5 "http://127.0.0.1:${WINBENCH_TUNNEL_PORT:-18765}/health")"
echo "PASS"

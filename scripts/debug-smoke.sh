#!/usr/bin/env bash
# Smoke test of the debugging tools: tool PATH, crash capture, dump analysis, live cdb session.
# Needs C:\bench\crash.exe (built by this script from crash.cs if missing). RPC_VIA=host bypasses the tunnel.
set -uo pipefail
R="$(cd "$(dirname "$0")" && pwd)/rpc.sh"
export RPC_TIMEOUT="${RPC_TIMEOUT:-600}"
res() { python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("result") if d.get("ok") else "ERROR: "+str(d.get("error")))'; }
runout() { python3 -c 'import json,sys; d=json.load(sys.stdin); r=d.get("result",{}); print("exit", r.get("exit"), ((r.get("stdout","") or "")+(r.get("stderr","") or "")).strip()[:'"${1:-200}"']) if d.get("ok") else print("ERROR: "+str(d.get("error")))'; }
J() { python3 -c 'import json,sys; print(json.dumps(dict(a.split("=",1) for a in sys.argv[1:])))' "$@"; }

echo "## procdump on PATH";   "$R" run '{"cmd":"procdump -accepteula -?","timeout":30}' | runout 80
echo "## cdb on PATH";        "$R" run '{"cmd":"cdb -version","timeout":30}' | runout
echo "## build crasher";      "$R" run '{"cmd":"if not exist C:\\bench\\crash.exe C:\\Windows\\Microsoft.NET\\Framework64\\v4.0.30319\\csc.exe /nologo /unsafe /out:C:\\bench\\crash.exe C:\\bench\\crash.cs","timeout":120}' | runout
echo "## crash it";           "$R" run '{"cmd":"C:\\bench\\crash.exe","timeout":60}' | runout
sleep 8
echo "## crashes";            "$R" crashes '{"since_minutes":3}' > /tmp/winbench-crashes.json; python3 -c 'import json; d=json.load(open("/tmp/winbench-crashes.json")); [print(c["time"], c["exe"], "pid", c["pid"], c["exception"], "dump:", c["dump"]) for c in d.get("result",[])]'
DUMP=$(python3 -c 'import json; d=json.load(open("/tmp/winbench-crashes.json")); r=d.get("result") or []; print(next((c["dump"] for c in r if c.get("dump")), ""))')
if [[ -n "$DUMP" ]]; then
  echo "## analyze_dump $DUMP"; "$R" analyze_dump "$(J dump_path="$DUMP")" | python3 -c 'import json,sys; d=json.load(sys.stdin); r=d.get("result"); o=r["output"] if d.get("ok") else str(d.get("error")); import re; print("cdb:", r.get("cdb") if d.get("ok") else ""); print("\n".join(l for l in o.splitlines() if re.search(r"EXCEPTION_CODE|FAULTING_IP|STACK_TEXT|SYMBOL_NAME|PROCESS_NAME|ExceptionCode", l))[:800])'
else
  echo "no dump matched"
fi

echo "## live debugger: attach to notepad"
"$R" kill '{"target":"notepad.exe"}' >/dev/null
"$R" start '{"path":"notepad.exe"}' >/dev/null; "$R" wait_for '{"window":"Notepad","timeout":15}' >/dev/null
# start() returns the launcher stub's pid for packaged apps; take the pid that owns the window instead
PID=$("$R" list_windows '{}' | python3 -c 'import json,sys; r=json.load(sys.stdin).get("result",[]); print(next((w["pid"] for w in r if "Notepad" in w["title"]), 0))')
echo "notepad pid $PID"
SID=$("$R" dbg_open "{\"target\":$PID}" | python3 -c 'import json,sys; d=json.load(sys.stdin); r=d.get("result"); print(r["session"] if d.get("ok") else "ERR "+str(d.get("error")))'); echo "session $SID"
echo "## lm m notepad";       "$R" dbg_cmd "$(J session="$SID" command="lm m notepad")" | python3 -c 'import json,sys; d=json.load(sys.stdin); r=d.get("result",{}); print("at_prompt", r.get("at_prompt"), "|", " ".join(r.get("output","").split())[:160]) if d.get("ok") else print("ERROR", d.get("error"))'
echo "## g (3s timeout)";     "$R" dbg_cmd '{"session":"'"$SID"'","command":"g","timeout":3}' | python3 -c 'import json,sys; d=json.load(sys.stdin); r=d.get("result",{}); print("at_prompt", r.get("at_prompt"), "|", r.get("output","")[-120:].strip()) if d.get("ok") else print("ERROR", d.get("error"))'
echo "## r rip (break_first)"; "$R" dbg_cmd '{"session":"'"$SID"'","command":"r rip","break_first":true}' | python3 -c 'import json,sys; d=json.load(sys.stdin); r=d.get("result",{}); print("at_prompt", r.get("at_prompt"), "|", " ".join(r.get("output","").split())[-160:]) if d.get("ok") else print("ERROR", d.get("error"))'
echo "## dbg_close (detach)"; "$R" dbg_close "$(J session="$SID")" | res
echo "## notepad still alive"; "$R" processes '{"filter":"notepad"}' | python3 -c 'import json,sys; r=json.load(sys.stdin).get("result",[]); print([p["pid"] for p in r])'
"$R" kill '{"target":"notepad.exe"}' >/dev/null

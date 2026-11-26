#!/usr/bin/env bash
# End-to-end smoke test of the in-VM agent through rpc.sh (set RPC_VIA=host to bypass the tunnel).
set -uo pipefail
R="$(cd "$(dirname "$0")" && pwd)/rpc.sh"
res() { python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("result") if d.get("ok") else "ERROR: "+str(d.get("error")))'; }
TEXT='Příliš žluťoučký kůň +^%~(){}'

echo "## reset notepad (kill + forget saved tabs)"
"$R" kill '{"target":"notepad.exe"}' | res
"$R" run '{"cmd":"del /q \"%LOCALAPPDATA%\\Packages\\Microsoft.WindowsNotepad_8wekyb3d8bbwe\\LocalState\\TabState\\*\" 2>nul & echo cleared","timeout":20}' | python3 -c 'import json,sys; print(json.load(sys.stdin).get("result",{}).get("stdout","").strip())'
echo "## start notepad";        "$R" start '{"path":"notepad.exe"}' | res
echo "## wait_for";             "$R" wait_for '{"window":"Notepad","timeout":20}' | res
DESC=$("$R" screen_describe '{"window":"Notepad"}')
ID=$(printf '%s' "$DESC" | python3 -c '
import json,sys,re; t=json.load(sys.stdin).get("result",""); m=re.search(r"^\s*(e\d+) \| (Document|Edit) ", t, re.M); print(m.group(1) if m else "none")')
HWND=$(printf '%s' "$DESC" | python3 -c 'import json,sys,re; t=json.load(sys.stdin).get("result",""); m=re.search(r"\(hwnd (0x[0-9a-f]+)\)", t); print(m.group(1) if m else "")')
echo "## text area: $ID in window $HWND"
echo "## click";                "$R" ui_click "{\"element\":\"$ID\"}" | res
echo "## type";                 "$R" type_text "$(python3 -c 'import json,sys; print(json.dumps({"text": sys.argv[1]}))' "$TEXT")" | res
sleep 1
echo "## value after typing";   "$R" screen_describe "{\"window\":\"$HWND\",\"max_nodes\":2}" | python3 -c '
import json,sys,re; d=json.load(sys.stdin); t=d.get("result",""); m=re.search(r"value=\"([^\"]*)\"", t); print(m.group(1) if m else t[-300:])'
echo "## expected:             $TEXT"
echo "## set_value + ocr (plain English, no spell-check squiggles)"
"$R" ui_set_value "{\"element\":\"$ID\",\"text\":\"The quick brown fox jumps over the lazy dog\"}" | res
sleep 1.5
"$R" screen_ocr '{"region":[160,225,1110,300]}' | python3 -c 'import json,sys; d=json.load(sys.stdin); print([x["text"] for x in d.get("result",[])] if d.get("ok") else d)'
echo "## kill notepad";         "$R" kill '{"target":"notepad.exe"}' | res
echo "## stale check with the Run dialog (deterministic close)"
"$R" keys '{"combo":"win+r"}' >/dev/null; sleep 1.5
RID=$("$R" screen_describe '{"window":"Run"}' | python3 -c 'import json,sys,re; t=json.load(sys.stdin).get("result",""); m=re.search(r"^\s*(e\d+) \| Edit ", t, re.M); print(m.group(1) if m else "none")')
echo "run dialog edit: $RID";   "$R" keys '{"combo":"esc"}' >/dev/null; sleep 1
echo "## stale click (expect error)"; "$R" ui_click "{\"element\":\"$RID\"}" | res
echo "## windows";              "$R" list_windows '{}' | python3 -c 'import json,sys; d=json.load(sys.stdin); print([w["title"] for w in d.get("result",[])])'
echo "## screenshot";           "$R" screenshot '{}' | python3 -c 'import json,sys; d=json.load(sys.stdin); r=d.get("result",{}); print(r.get("width"), "x", r.get("height"), "png_b64 len", len(r.get("png_b64","")))'
echo "## procdump";             "$R" run '{"cmd":"procdump -accepteula -?","timeout":30}' | python3 -c 'import json,sys; d=json.load(sys.stdin); r=d.get("result",{}); print("exit", r.get("exit"), "|", " ".join(r.get("stdout","").split())[:70])'

"""Crash capture, post-mortem analysis, event log and live cdb sessions. Windows only."""

import base64
import ctypes
import glob
import json
import os
import re
import shlex
import subprocess
import time

from . import config, procs
from .sessions import SessionStore

SESSIONS = SessionStore(limit=4)
DBG_PIDS: dict[str, int] = {}
AT_PROMPT: dict[str, bool] = {}  # last known debugger state per session (True = stopped at a cdb prompt)
PROMPT = r"^\d+:\d+(:x86)?>\s*$"
WER_DIRS = [
    r"C:\ProgramData\Microsoft\Windows\WER\ReportArchive",
    r"C:\ProgramData\Microsoft\Windows\WER\ReportQueue",
]


def _ps(script: str, timeout: int = 120) -> str:
    enc = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    r = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", enc],
        capture_output=True,
        timeout=timeout,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return r.stdout.decode("utf-8", errors="replace")


def _json(text: str):
    text = text.strip()
    if not text:
        return []
    data = json.loads(text)
    return data if isinstance(data, list) else [data]


def _env() -> dict:
    return procs.tool_env()


def find_cdb() -> str:
    candidates = [
        r"C:\Program Files (x86)\Windows Kits\10\Debuggers\x64\cdb.exe",
        r"C:\Program Files\Windows Kits\10\Debuggers\x64\cdb.exe",
    ]
    candidates += glob.glob(r"C:\Program Files\WindowsApps\Microsoft.WinDbg_*\amd64\cdb.exe")
    for c in candidates:
        if os.path.isfile(c):
            return c
    raise FileNotFoundError("cdb.exe not found; install WinDbg (winget install Microsoft.WinDbg) or the SDK debuggers")


# ---- post-mortem -------------------------------------------------------


def event_log(log: str = "Application", since_minutes: int = 60, source: str | None = None, max_events: int = 50) -> list[dict]:
    flt = f"@{{LogName='{log}'; StartTime=(Get-Date).AddMinutes(-{int(since_minutes)})"
    if source:
        flt += f"; ProviderName='{source}'"
    flt += "}"
    script = (
        "$ErrorActionPreference='SilentlyContinue'; "
        f"$e = Get-WinEvent -FilterHashtable {flt} -MaxEvents {int(max_events)}; "
        "$e | ForEach-Object { [pscustomobject]@{ time=$_.TimeCreated.ToString('yyyy-MM-dd HH:mm:ss'); id=$_.Id; "
        "level=$_.LevelDisplayName; source=$_.ProviderName; message=([string]$_.Message) } } "
        "| ConvertTo-Json -Compress -Depth 2"
    )
    rows = _json(_ps(script))
    for r in rows:
        msg = (r.get("message") or "").replace("\r", "")
        r["message"] = msg[:400] + ("..." if len(msg) > 400 else "")
    return rows


def _dumps() -> list[dict]:
    out = []
    for p in glob.glob(os.path.join(config.DUMP_DIR, "*.dmp")):
        st = os.stat(p)
        out.append({"path": p, "mtime": st.st_mtime, "size": st.st_size, "name": os.path.basename(p).lower()})
    return out


def _wer_reports(exe: str, when: float) -> list[str]:
    hits = []
    stem = os.path.splitext(exe)[0].lower()
    for d in WER_DIRS:
        for p in glob.glob(os.path.join(d, "AppCrash_*")):
            if stem in os.path.basename(p).lower() and abs(os.stat(p).st_mtime - when) < 300:
                hits.append(p)
    return hits


def crashes(since_minutes: int = 60) -> list[dict]:
    script = (
        "$ErrorActionPreference='SilentlyContinue'; "
        f"$e = Get-WinEvent -FilterHashtable @{{LogName='Application'; Id=1000; StartTime=(Get-Date).AddMinutes(-{int(since_minutes)})}} -MaxEvents 50; "
        "$e | ForEach-Object { $p = $_.Properties | ForEach-Object { [string]$_.Value }; [pscustomobject]@{ "
        "time=$_.TimeCreated.ToString('yyyy-MM-dd HH:mm:ss'); epoch=([DateTimeOffset]$_.TimeCreated).ToUnixTimeSeconds(); "
        "exe=$p[0]; module=$p[3]; exception=$p[6]; offset=$p[7]; pid=$p[8]; exe_path=$p[10]; module_path=$p[11]; report=$p[12] } } "
        "| ConvertTo-Json -Compress -Depth 2"
    )
    rows = _json(_ps(script))
    dumps = _dumps()
    out = []
    for r in rows:
        exe = (r.get("exe") or "").lower()
        when = float(r.get("epoch") or 0)
        dump = None
        for d in sorted(dumps, key=lambda d: abs(d["mtime"] - when)):
            if d["name"].startswith(exe) and abs(d["mtime"] - when) < 120:
                dump = d["path"]
                break
        s = str(r.get("pid") or "0").strip()
        try:
            pid = int(s, 16) if s.lower().startswith("0x") else int(s)  # property is decimal; the message renders it as hex
        except ValueError:
            pid = None
        out.append(
            {
                "time": r.get("time"),
                "exe": r.get("exe"),
                "exe_path": r.get("exe_path"),
                "pid": pid,
                "module": r.get("module"),
                "module_path": r.get("module_path"),
                "exception": r.get("exception"),
                "offset": r.get("offset"),
                "dump": dump,
                "wer_report": _wer_reports(exe, when),
            }
        )
    return out


def analyze_dump(dump_path: str, timeout: int = 180) -> dict:
    if not os.path.isfile(dump_path):
        raise FileNotFoundError(dump_path)
    cdb = find_cdb()
    r = subprocess.run(
        [cdb, "-lines", "-z", dump_path, "-c", "!analyze -v; q"],
        capture_output=True,
        timeout=timeout,
        env=_env(),
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    out = r.stdout.decode("utf-8", errors="replace")
    i = out.find("!analyze -v")
    if i > 0:
        out = out[i:]
    if len(out) > 65536:
        out = "[head truncated]\n" + out[-65536:]
    return {"output": out, "cdb": cdb, "exit": r.returncode}


# ---- live debugger -----------------------------------------------------


def _is_pid(target) -> bool:
    return isinstance(target, int) or (isinstance(target, str) and target.strip().isdigit())


def dbg_open(target, args: str = "", timeout: float = 120) -> dict:
    import psutil

    cdb = find_cdb()
    cwd = config.BENCH_DIR if os.path.isdir(config.BENCH_DIR) else None
    if _is_pid(target):
        pid = int(target)
        if not psutil.pid_exists(pid):
            raise LookupError(f"no process with pid {pid} (launcher stubs exit at once; use the pid from processes/list_windows)")
        sid = SESSIONS.open([cdb, "-lines", "-p", str(pid)], cwd=cwd, env=_env())
    else:
        pid = None
        if not os.path.isfile(str(target)):
            raise FileNotFoundError(f"exe not found: {target}")
        # one command line string so the user's own quoting reaches the debuggee unchanged
        cmdline = subprocess.list2cmdline([cdb, "-lines", str(target)]) + (f" {args.strip()}" if args and args.strip() else "")
        sid = SESSIONS.open(cmdline, cwd=cwd, env=_env(), shell_string=True)
    sess = SESSIONS.get(sid)
    r = sess.send("", until=PROMPT, timeout=float(timeout))
    if not r["matched"]:
        SESSIONS.close(sid)
        state = "exited" if not r["alive"] else f"still running after {timeout}s"
        raise RuntimeError(f"cdb did not reach a prompt ({state}): {r['output'][-4000:]}")
    output = r["output"]
    AT_PROMPT[sid] = True
    if pid is None:
        info = sess.send("|.\n", until=PROMPT, timeout=15)
        m = re.search(r"\bid:\s*([0-9a-fA-F]+)", info["output"])
        if m:
            pid = int(m.group(1), 16)
    if pid:
        DBG_PIDS[sid] = pid
    return {"session": sid, "pid": pid, "output": output[-8000:]}


def _break(pid: int) -> None:
    k32 = ctypes.windll.kernel32
    h = k32.OpenProcess(0x1F0FFF, False, int(pid))
    if not h:
        raise OSError(f"OpenProcess({pid}) failed: {ctypes.get_last_error()}")
    try:
        if not k32.DebugBreakProcess(h):
            raise OSError(f"DebugBreakProcess({pid}) failed")
    finally:
        k32.CloseHandle(h)


def _break_to_prompt(session: str, sess) -> str:
    """Interrupt a running debuggee and wait for the prompt; returns whatever cdb printed meanwhile."""
    pid = DBG_PIDS.get(session)
    if not pid:
        raise RuntimeError("debuggee pid unknown; cannot break")
    _break(pid)
    r = sess.send("", until=PROMPT, timeout=15)
    AT_PROMPT[session] = r["matched"]
    return (r.get("earlier") or "") + r["output"]


def dbg_cmd(session: str, command: str, timeout: float = 60, break_first: bool = False) -> dict:
    sess = SESSIONS.get(session)
    if not sess.alive:
        raise RuntimeError(f"session {session} has exited")
    pre = ""
    if break_first:
        pre = _break_to_prompt(session, sess)
    r = sess.send(command.rstrip("\n") + "\n", until=PROMPT, timeout=float(timeout))
    AT_PROMPT[session] = r["matched"]
    earlier = (r.get("earlier") or "").strip()
    out = ""
    if earlier:
        out += "[earlier output, e.g. a breakpoint hit after the previous call returned]\n" + earlier + "\n[end of earlier output]\n"
    out += pre + r["output"]
    if not r["matched"] and r["alive"]:
        out += f"\n[target still running after {timeout}s; use break_first=true or wait]"
    return {"output": out[-65536:], "at_prompt": r["matched"], "alive": r["alive"]}


def dbg_close(session: str, detach: bool = True) -> dict:
    sess = SESSIONS.get(session)
    text: str | None = "qd\n" if detach else "q\n"
    if not sess.alive:
        text = None
    elif detach and not AT_PROMPT.get(session, True):
        # cdb only reads commands at a prompt; a running target must be interrupted first or the
        # forced kill of cdb would take the debuggee down with it
        try:
            _break_to_prompt(session, sess)
        except Exception:  # noqa: BLE001
            pass
    r = SESSIONS.close(session, text)
    DBG_PIDS.pop(session, None)
    AT_PROMPT.pop(session, None)
    return {"session": session, "exit": r["exit"], "detached": bool(detach)}


def stopped_pids() -> dict[int, str]:
    """Debuggee pid -> session id for every debuggee sitting at a cdb prompt. Such a process is frozen: its windows
    never answer UI Automation, so UI calls on them must be refused instead of hanging the desktop worker."""
    return {pid: sid for sid, pid in DBG_PIDS.items() if AT_PROMPT.get(sid)}


def dbg_sessions() -> list[dict]:
    rows = SESSIONS.list()
    for r in rows:
        r["debuggee_pid"] = DBG_PIDS.get(r["sid"])
    return rows

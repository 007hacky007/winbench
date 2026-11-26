"""Run commands, start/kill/list processes. Import-safe on any OS."""

import os
import re
import shlex
import subprocess
import sys
import threading
import time
from typing import Callable

import psutil

IS_WIN = sys.platform == "win32"

# filled in by uia on Windows so `processes` can show window titles
window_titles_by_pid: Callable[[], dict[int, list[str]]] | None = None

SYMBOL_PATH = r"srv*C:\symbols*https://msdl.microsoft.com/download/symbols"


def tool_dirs() -> list[str]:
    import glob

    return [
        r"C:\tools\sysinternals",
        r"C:\Program Files (x86)\Windows Kits\10\Debuggers\x64",
        *sorted(glob.glob(r"C:\Program Files\WindowsApps\Microsoft.WinDbg_*\amd64"), reverse=True),
        r"C:\Program Files\Python312",
        r"C:\Program Files\Python312\Scripts",
    ]


def tool_env(base: dict | None = None, dirs: list[str] | None = None) -> dict:
    """Environment for child processes: tool folders first on PATH (the logon session's PATH predates setup)."""
    env = dict(os.environ if base is None else base)
    existing = [d for d in (tool_dirs() if dirs is None else dirs) if os.path.isdir(d)]
    current = env.get("PATH", "")
    env["PATH"] = os.pathsep.join(existing + ([current] if current else []))
    env.setdefault("_NT_SYMBOL_PATH", SYMBOL_PATH)
    return env


def _argv(cmd: str, shell: str) -> list[str]:
    shell = (shell or "cmd").lower()
    if shell == "powershell":
        exe = "powershell.exe" if IS_WIN else "pwsh"
        return [exe, "-NoProfile", "-NonInteractive", "-Command", cmd]
    if shell == "cmd":
        return ["cmd.exe", "/d", "/c", cmd] if IS_WIN else ["/bin/sh", "-c", cmd]
    raise ValueError(f"unknown shell {shell!r} (cmd|powershell)")


def _kill_tree(pid: int) -> list[int]:
    killed: list[int] = []
    try:
        parent = psutil.Process(pid)
    except psutil.NoSuchProcess:
        return killed
    procs = parent.children(recursive=True) + [parent]
    for p in procs:
        try:
            p.kill()
            killed.append(p.pid)
        except psutil.NoSuchProcess:
            pass
    psutil.wait_procs(procs, timeout=5)
    return killed


def decode_output(data: bytes) -> str:
    """Decode child output: UTF-8 normally, UTF-16LE when a BOM is present or the bytes look like UTF-16
    (Sysinternals tools write UTF-16 to redirected handles)."""
    if not data:
        return ""
    if data.startswith(b"\xff\xfe"):
        return data[2:].decode("utf-16-le", errors="replace")
    if data.startswith(b"\xfe\xff"):
        return data[2:].decode("utf-16-be", errors="replace")
    sample = data[:4096]
    if len(sample) >= 4 and sample[1::2].count(0) > len(sample) // 2 - len(sample) // 8:
        return data.decode("utf-16-le", errors="replace")
    return data.decode("utf-8", errors="replace")


def _cap(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[-limit:], True


def _pump(stream, buf: bytearray, lock: threading.Lock) -> None:
    # raw os.read: no BufferedReader lock, so the caller is never blocked by a reader stuck on a grandchild's pipe
    fd = stream.fileno()
    try:
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            with lock:
                buf.extend(chunk)
    except (OSError, ValueError):
        pass


AGENT_TASK = "winbench-agent"


def _targets_agent(cmd: str) -> bool:
    """True when a shell command would terminate this agent: taskkill / Stop-Process / wmic aimed at our pid or image.
    A model once ran `taskkill /F /PID <agent pid>` to "restart the server" and lost the bench until a human stepped in."""
    low = cmd.lower()
    me = re.escape(str(os.getpid()))
    if re.search(rf"(/pid\s+|-id\s+|-processid\s+|\bkill\s+){me}\b", low):
        return True
    names = {n.lower() for n in _own_names()}
    names |= {n[:-4] for n in names if n.endswith(".exe")}
    for n in sorted(names, key=len, reverse=True):
        esc = re.escape(n)
        if re.search(rf"/im\s+[\"']?{esc}(\.exe)?\b", low):
            return True
        if re.search(rf"-(process)?name\s+[\"']?{esc}(\.exe)?\b", low):
            return True
        if re.search(rf"name\s*=\s*[\"']?{esc}(\.exe)?\b", low) and ("delete" in low or "terminate" in low):
            return True
    return False


def agent_respawn_argv(python_exe: str) -> list[str]:
    """Command that restarts the agent after this process exits: through its Scheduled Task (so the new instance is
    the supervised one), falling back to a direct launch when the task is missing. Runs windowless."""
    code = (
        "import subprocess,sys,time; time.sleep(1.5); "
        f"r=subprocess.run(['schtasks','/Run','/TN','{AGENT_TASK}'],creationflags=0x08000000); "
        "r.returncode==0 or subprocess.Popen([sys.executable,'-m','winbench_agent'],creationflags=0x08000208)"
    )
    return [python_exe, "-c", code]


def run(cmd: str, cwd: str | None = None, timeout: int = 60, shell: str = "cmd", max_output: int = 65536) -> dict:
    """Run a command and wait for it. Output is read by background threads, so a grandchild that keeps the
    pipes open (a detached GUI app, a backgrounded job) cannot block the return after the timeout."""
    if _targets_agent(cmd):
        raise PermissionError(
            f"refusing: that command would kill the winbench agent itself (pid {os.getpid()}, task {AGENT_TASK}); "
            "use agent_restart instead"
        )
    t0 = time.monotonic()
    flags = subprocess.CREATE_NEW_PROCESS_GROUP if IS_WIN else 0
    proc = subprocess.Popen(
        _argv(cmd, shell),
        cwd=cwd or None,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=flags,
        env=tool_env(),
    )
    lock = threading.Lock()
    out_buf, err_buf = bytearray(), bytearray()
    readers = [
        threading.Thread(target=_pump, args=(proc.stdout, out_buf, lock), daemon=True),
        threading.Thread(target=_pump, args=(proc.stderr, err_buf, lock), daemon=True),
    ]
    for r in readers:
        r.start()
    timed_out = False
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_tree(proc.pid)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
    for r in readers:
        r.join(timeout=1.0)  # grandchildren may hold the pipes; the daemon readers then finish on their own later
    with lock:
        out, err = bytes(out_buf), bytes(err_buf)
    stdout, t1 = _cap(decode_output(out), max_output)
    stderr, t2 = _cap(decode_output(err), max_output)
    return {
        "exit": None if timed_out else proc.returncode,
        "stdout": stdout,
        "stderr": stderr,
        "timed_out": timed_out,
        "duration_s": round(time.monotonic() - t0, 2),
        "truncated": t1 or t2,
    }


def build_cmdline(path: str, args: str = "") -> str:
    """Windows command line: the executable quoted if needed, the user's argument string appended verbatim
    (so quotes the user wrote reach the program as written)."""
    exe = subprocess.list2cmdline([path])
    return f"{exe} {args.strip()}" if args and args.strip() else exe


def start(path: str, args: str = "", cwd: str | None = None) -> dict:
    kwargs: dict = dict(cwd=cwd or None, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=tool_env())
    if IS_WIN:
        kwargs["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        cmdline = build_cmdline(path, args)
        proc = subprocess.Popen(cmdline, **kwargs)
        return {"pid": proc.pid, "argv": [cmdline]}
    argv = [path] + (shlex.split(args) if args else [])
    kwargs["start_new_session"] = True
    proc = subprocess.Popen(argv, **kwargs)
    return {"pid": proc.pid, "argv": argv}


def processes(filter: str | None = None) -> list[dict]:
    titles = {}
    if window_titles_by_pid is not None:
        try:
            titles = window_titles_by_pid()
        except Exception:  # noqa: BLE001
            titles = {}
    needle = (filter or "").lower()
    out = []
    for p in psutil.process_iter(["pid", "name", "exe", "memory_info", "create_time"]):
        info = p.info
        name = info.get("name") or ""
        exe = info.get("exe") or ""
        if needle and needle not in name.lower() and needle not in exe.lower() and needle != str(info["pid"]):
            continue
        mem = info.get("memory_info")
        out.append(
            {
                "pid": info["pid"],
                "name": name,
                "exe": exe,
                "rss_mb": round(mem.rss / 1048576, 1) if mem else None,
                "started": time.strftime("%H:%M:%S", time.localtime(info["create_time"])) if info.get("create_time") else None,
                "windows": titles.get(info["pid"], []),
            }
        )
    return out


def defender_state(process_names) -> str:
    """'running' when the Defender engine (MsMpEng.exe) is alive, else 'off'. Defender was disabled on purpose on
    this bench; a Windows Update can bring it back and quarantine the binaries under test."""
    return "running" if any((n or "").lower() == "msmpeng.exe" for n in process_names) else "off"


def current_defender_state() -> str:
    return defender_state(p.info.get("name") for p in psutil.process_iter(["name"]))


def _own_names() -> set[str]:
    me = os.path.basename(sys.executable).lower()
    return {me, me[:-4] if me.endswith(".exe") else me, "pythonw.exe", "pythonw"}


def kill(target: int | str) -> dict:
    if isinstance(target, int) or (isinstance(target, str) and target.isdigit()):
        pid = int(target)
        if pid == os.getpid():
            raise PermissionError("refusing to kill the winbench agent itself (use agent_restart)")
        return {"killed": _kill_tree(pid)}
    name = str(target).lower()
    bare = name[:-4] if name.endswith(".exe") else name
    if name in _own_names() or bare in _own_names():
        raise PermissionError("refusing to kill the winbench agent's interpreter (use agent_restart)")
    killed: list[int] = []
    for p in psutil.process_iter(["pid", "name"]):
        pname = (p.info.get("name") or "").lower()
        pbare = pname[:-4] if pname.endswith(".exe") else pname
        if pbare == bare and p.info["pid"] != os.getpid():
            killed.extend(_kill_tree(p.info["pid"]))
    return {"killed": sorted(set(killed))}


def modules(pid: int) -> list[dict]:
    proc = psutil.Process(int(pid))
    seen: dict[str, dict] = {}
    for m in proc.memory_maps(grouped=False):
        path = getattr(m, "path", "") or ""
        if not path or path.startswith("["):
            continue
        addr = getattr(m, "addr", "")
        base = addr.split("-")[0] if addr else ""
        if path not in seen:
            seen[path] = {"path": path, "base": base, "size": 0}
        seen[path]["size"] += getattr(m, "rss", 0) or 0
    return sorted(seen.values(), key=lambda d: d["path"].lower())

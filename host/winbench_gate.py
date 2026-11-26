#!/usr/bin/env python3
"""winbench host gate: forced SSH command that whitelists operations on the one bench VM.

Installed by scripts/install-host.sh (default /usr/local/sbin/winbench-gate) and bound to one key in root's
authorized_keys with restrict,port-forwarding,permitopen="<vm-ip>:<agent-port>". The VM id and address come from
/etc/winbench-gate.conf (KEY=value, written by install-host.sh). Reads SSH_ORIGINAL_COMMAND; anything outside the
whitelist exits 2.
"""

import datetime
import fcntl
import json
import os
import re
import shlex
import socket
import struct
import subprocess
import sys
import time
import zlib

CONF_PATH = "/etc/winbench-gate.conf"
LOG_PATH = "/var/log/winbench-gate.log"
LEASE_DIR = "/var/lib/winbench-gate"
# set by load_conf() from CONF_PATH before any op runs
VMID = ""
QMP_SOCK = ""
SCREEN_PPM = ""
AGENT_HEALTH_URL = ""

IP_RE = re.compile(r"^\d{1,3}(\.\d{1,3}){3}$")


def load_conf(path: str | None = None) -> None:
    global VMID, QMP_SOCK, SCREEN_PPM, AGENT_HEALTH_URL
    path = path or CONF_PATH
    conf: dict[str, str] = {}
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, _, v = line.partition("=")
                conf[k.strip()] = v.strip().strip("'\"")
    vmid, ip, port = conf.get("WINBENCH_VMID", ""), conf.get("WINBENCH_VM_IP", ""), conf.get("WINBENCH_AGENT_PORT", "8765")
    if not vmid.isdigit() or not IP_RE.match(ip) or not port.isdigit():
        raise ValueError(f"{path}: WINBENCH_VMID, WINBENCH_VM_IP and WINBENCH_AGENT_PORT must be set (digits / IPv4)")
    VMID = vmid
    QMP_SOCK = f"/var/run/qemu-server/{VMID}.qmp"
    SCREEN_PPM = f"/run/winbench-gate-screen-{VMID}.ppm"
    AGENT_HEALTH_URL = f"http://{ip}:{port}/health"

SNAP_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
KEY_RE = re.compile(r"^[a-z0-9_]+(-[a-z0-9_]+)*$")

# op -> (min args, max args); None = unbounded
OPS = {
    "status": (0, 0),
    "start": (0, 0),
    "stop": (0, 0),
    "shutdown": (0, 0),
    "reset": (0, 0),
    "agent-ping": (0, 0),
    "agent-start": (0, 0),
    "snapshots": (0, 0),
    "snapshot": (1, 1),
    "rollback": (1, 1),
    "delsnapshot": (1, 1),
    "screenshot": (0, 0),
    "sendkey": (1, None),
    "lease": (1, 4),
}

# lease <action> args: who may use the VM (one holder, FIFO queue of waiting sessions; see lease_apply)
LEASE_ARITY = {"status": 0, "acquire": 3, "steal": 3, "beat": 2, "release": 1}
SID_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
LABEL_RE = re.compile(r"^[A-Za-z0-9._@:+-]{1,60}$")

USAGE = (
    "usage: status | start | stop | shutdown | reset | agent-ping | agent-start | snapshots | "
    "snapshot <name> | rollback <name> | delsnapshot <name> | screenshot | sendkey <qcode>... | "
    "lease status | lease acquire|steal <sid> <idle_s> <label> | lease beat <sid> <0|1> | lease release <sid>\n"
)


PROTECTED_SNAPSHOTS = {"clean", "pre-winbench"}


def parse_command(s: str) -> tuple[str, list[str]]:
    try:
        parts = shlex.split(s or "")
    except ValueError as e:
        raise ValueError(f"cannot parse command: {e}") from None
    if not parts:
        raise ValueError("empty command")
    op, args = parts[0], parts[1:]
    if op not in OPS:
        raise ValueError(f"unknown op {op!r}")
    lo, hi = OPS[op]
    if len(args) < lo or (hi is not None and len(args) > hi):
        raise ValueError(f"wrong number of arguments for {op}")
    if op in ("snapshot", "rollback", "delsnapshot") and not SNAP_RE.match(args[0]):
        raise ValueError("snapshot name must match [A-Za-z0-9_-]{1,40}")
    if op == "delsnapshot" and args[0] in PROTECTED_SNAPSHOTS:
        raise ValueError(f"snapshot {args[0]!r} is protected and cannot be deleted through the gate")
    if op == "sendkey":
        for k in args:
            if not KEY_RE.match(k):
                raise ValueError(f"bad key {k!r}")
    if op == "lease":
        validate_lease_args(args)
    return op, args


def validate_lease_args(args: list[str]) -> None:
    action, rest = args[0], args[1:]
    if action not in LEASE_ARITY:
        raise ValueError(f"unknown lease action {action!r}")
    if len(rest) != LEASE_ARITY[action]:
        raise ValueError(f"wrong number of arguments for lease {action}")
    if rest and not SID_RE.match(rest[0]):
        raise ValueError("session id must match [A-Za-z0-9_-]{1,40}")
    if action in ("acquire", "steal"):
        if not rest[1].isdigit() or not (LEASE_IDLE_MIN <= int(rest[1]) <= LEASE_IDLE_MAX):
            raise ValueError(f"idle_s must be an integer {LEASE_IDLE_MIN}..{LEASE_IDLE_MAX}")
        if not LABEL_RE.match(rest[2]):
            raise ValueError("label must match [A-Za-z0-9._@:+-]{1,60}")
    if action == "beat" and rest[1] not in ("0", "1"):
        raise ValueError("beat flag must be 0 or 1")


# ---- lease: which client session owns the VM ---------------------------------
#
# Several MCP servers (one per Claude Code / pi session) share the bench VM. The state lives here on the host, not in the
# VM, so a rollback or reset cannot drop it. A session holds the lease or waits in a FIFO queue. Nobody has to
# unlock for the VM to come free again:
#   - every live session heartbeats ("beat") every ~30 s; a holder or queue entry not seen for LEASE_BEAT_TTL s
#     (process gone, Mac asleep, network down) is dropped;
#   - a holder that used no VM tool for its idle limit (chosen at acquire, LEASE_IDLE_MIN..MAX) is dropped even
#     while its process keeps heartbeating (a session left open overnight);
#   - "steal" takes the lease over at once, for a human who knows the holder is abandoned.
# The head of the queue is promoted whenever the lease is free. Why a session lost the lease is kept in "recent".

LEASE_BEAT_TTL = 120
LEASE_IDLE_MIN = 60
LEASE_IDLE_MAX = 4 * 3600
LEASE_RECENT = 20


LEASE_GRANT_LOG = 50


def lease_empty() -> dict:
    return {"holder": None, "queue": [], "recent": [], "grants": 0, "grant_log": [], "last_grant": {}}


def _lease_grant(state: dict, entry: dict, now: float) -> dict:
    """Make `entry` the holder. others_since = labels of the sessions that held the VM since this session last
    held it, so a session that lost the lease learns that its setup may be gone."""
    for k, v in (("grants", 0), ("grant_log", []), ("last_grant", {})):
        state.setdefault(k, v)
    sid = entry["sid"]
    prev = state["last_grant"].get(sid)
    others: list[str] = []
    if prev is not None:
        log_ = state["grant_log"]
        if log_ and log_[0][0] > prev + 1:
            others.append("(earlier sessions)")
        for n, other_sid, label in log_:
            if n > prev and other_sid != sid and label not in others:
                others.append(label)
    state["grants"] += 1
    n = state["grants"]
    state["grant_log"] = (state["grant_log"] + [[n, sid, entry["label"]]])[-LEASE_GRANT_LOG:]
    state["last_grant"][sid] = n
    if len(state["last_grant"]) > LEASE_GRANT_LOG:
        oldest = sorted(state["last_grant"].items(), key=lambda kv: kv[1])[: len(state["last_grant"]) - LEASE_GRANT_LOG]
        for k, _ in oldest:
            del state["last_grant"][k]
    return {**entry, "since": now, "last_seen": now, "last_used": now, "grant": n, "held_before": prev is not None, "others_since": others}


def _lease_end(state: dict, entry: dict, reason: str, now: float) -> None:
    state["recent"] = ([{"sid": entry["sid"], "label": entry["label"], "reason": reason, "at": now}] + state["recent"])[:LEASE_RECENT]


def lease_prune(state: dict, now: float) -> None:
    h = state["holder"]
    if h is not None:
        if now - h["last_seen"] > LEASE_BEAT_TTL:
            _lease_end(state, h, f"lease expired: no heartbeat for {int(now - h['last_seen'])} s (session gone?)", now)
            state["holder"] = None
        elif now - h["last_used"] > h["idle_s"]:
            _lease_end(state, h, f"lease expired: no VM tool used for {int(now - h['last_used']) // 60} min (idle limit {h['idle_s'] // 60} min)", now)
            state["holder"] = None
    keep = []
    for q in state["queue"]:
        if now - q["last_seen"] > LEASE_BEAT_TTL:
            _lease_end(state, q, "dropped from the queue: no heartbeat", now)
        else:
            keep.append(q)
    state["queue"] = keep
    if state["holder"] is None and state["queue"]:
        state["holder"] = _lease_grant(state, state["queue"].pop(0), now)


def lease_view(state: dict, sid: str | None, now: float) -> dict:
    h = state["holder"]
    holder = None
    if h is not None:
        holder = {
            "sid": h["sid"],
            "label": h["label"],
            "held_s": int(now - h["since"]),
            "idle_s": int(now - h["last_used"]),
            "idle_limit_s": h["idle_s"],
        }
    queue = [{"sid": q["sid"], "label": q["label"], "waiting_s": int(now - q["since"])} for q in state["queue"]]
    you, position = "none", 0
    if sid and h is not None and h["sid"] == sid:
        you = "holder"
    else:
        for i, q in enumerate(state["queue"]):
            if q["sid"] == sid:
                you, position = "queued", i + 1
    out = {"you": you, "position": position, "holder": holder, "queue": queue}
    if you == "holder":
        out["grant"] = h.get("grant", 0)
        out["held_before"] = bool(h.get("held_before"))
        out["others_since"] = list(h.get("others_since") or [])
    if sid and you == "none":
        ended = next((r for r in state["recent"] if r["sid"] == sid), None)
        if ended:
            out["ended"] = {"reason": ended["reason"], "ago_s": int(now - ended["at"])}
    return out


def lease_apply(state: dict, action: str, args: list[str], now: float) -> dict:
    """Pure state transition; mutates `state` and returns the caller's view of it."""
    sid = args[0] if args else None
    lease_prune(state, now)
    h = state["holder"]
    mine = h is not None and h["sid"] == sid
    queued = next((q for q in state["queue"] if q["sid"] == sid), None)
    if action == "acquire":
        idle_s, label = int(args[1]), args[2]
        if mine:
            h.update(last_seen=now, last_used=now, idle_s=idle_s, label=label)
        elif queued is not None:
            queued.update(last_seen=now, idle_s=idle_s, label=label)
        else:
            state["queue"].append({"sid": sid, "label": label, "idle_s": idle_s, "since": now, "last_seen": now})
    elif action == "steal":
        idle_s, label = int(args[1]), args[2]
        if not mine:
            if h is not None:
                _lease_end(state, h, f"lease taken over by {label} (steal)", now)
            state["queue"] = [q for q in state["queue"] if q["sid"] != sid]
            state["holder"] = _lease_grant(state, {"sid": sid, "label": label, "idle_s": idle_s}, now)
        else:
            h.update(last_seen=now, last_used=now, idle_s=idle_s)
    elif action == "beat":
        if mine:
            h["last_seen"] = now
            if args[1] == "1":
                h["last_used"] = now
        elif queued is not None:
            queued["last_seen"] = now
    elif action == "release":
        if mine:
            _lease_end(state, h, "released", now)
            state["holder"] = None
        elif queued is not None:
            state["queue"].remove(queued)
            _lease_end(state, queued, "left the queue", now)
    lease_prune(state, now)  # promotes the queue head when the lease came free
    return lease_view(state, sid, now)


def op_lease(args: list[str], lease_dir: str = LEASE_DIR) -> int:
    os.makedirs(lease_dir, mode=0o700, exist_ok=True)
    path = os.path.join(lease_dir, "lease.json")
    with open(os.path.join(lease_dir, "lease.lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            with open(path, encoding="utf-8") as fh:
                state = json.load(fh)
        except (OSError, ValueError):
            state = lease_empty()
        view = lease_apply(state, args[0], args[1:], time.time())
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
        os.replace(tmp, path)
    print(json.dumps(view))
    return 0


def ppm_to_png(data: bytes) -> bytes:
    parts = data.split(b"\n", 3)
    if len(parts) < 4 or parts[0].strip() != b"P6":
        raise ValueError("not a binary PPM")
    w, h = map(int, parts[1].split())
    px = parts[3]
    raw = b"".join(b"\x00" + px[y * w * 3 : (y + 1) * w * 3] for y in range(h))

    def chunk(tag: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + tag + body + struct.pack(">I", zlib.crc32(tag + body) & 0xFFFFFFFF)

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw, 6))
        + chunk(b"IEND", b"")
    )


class Qmp:
    def __init__(self, path: str):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(10)
        self.sock.connect(path)
        self.f = self.sock.makefile("rw")
        self.f.readline()  # greeting
        self.cmd("qmp_capabilities")

    def cmd(self, name: str, args: dict | None = None) -> dict:
        msg = {"execute": name}
        if args:
            msg["arguments"] = args
        self.f.write(json.dumps(msg) + "\n")
        self.f.flush()
        while True:
            line = self.f.readline()
            if not line:
                raise RuntimeError("QMP connection closed")
            r = json.loads(line)
            if "return" in r or "error" in r:
                if "error" in r:
                    raise RuntimeError(f"QMP error: {r['error'].get('desc', r['error'])}")
                return r

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


def qmp_send_keys(sock_path: str, keys: list[str], hold_ms: int = 40, gap_s: float = 0.045) -> None:
    q = Qmp(sock_path)
    try:
        for k in keys:
            q.cmd("send-key", {"keys": [{"type": "qcode", "data": p} for p in k.split("-")], "hold-time": hold_ms})
            time.sleep(gap_s)
    finally:
        q.close()


def qmp_screendump(sock_path: str, out_path: str) -> None:
    q = Qmp(sock_path)
    try:
        q.cmd("screendump", {"filename": out_path})
    finally:
        q.close()


def _qm(*args: str, capture: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(["qm", *args], capture_output=capture, text=True)


AGENT_TASK = "winbench-agent"


def winbench_agent_alive() -> bool:
    """Does the in-VM winbench agent answer /health (unauthenticated) from the host?"""
    try:
        r = subprocess.run(
            ["curl", "-s", "-m", "3", "-o", "/dev/null", "-w", "%{http_code}", AGENT_HEALTH_URL], capture_output=True, text=True
        )
    except OSError:
        return False
    return r.stdout.strip() == "200"


def op_status() -> int:
    r = _qm("status", VMID, "--verbose", capture=True)
    keep = ("status:", "uptime:", "pid:", "qmpstatus:")
    for line in r.stdout.splitlines():
        if line.startswith(keep):
            print(line)
    ping = _qm("agent", VMID, "ping", capture=True)
    # two different agents: QEMU's guest agent (qm guest exec path) and the winbench HTTP agent the tools talk to
    print("qemu-agent: " + ("ok" if ping.returncode == 0 else "down"))
    print("winbench-agent: " + ("ok" if winbench_agent_alive() else "down"))
    return r.returncode


def op_agent_start() -> int:
    """Start the winbench agent's Scheduled Task through the QEMU guest agent (works when the HTTP agent is dead)."""
    return _qm("guest", "exec", VMID, "--timeout", "30", "--", "schtasks", "/Run", "/TN", AGENT_TASK).returncode


def op_rollback(name: str) -> int:
    r = _qm("rollback", VMID, name)
    if r.returncode != 0:
        return r.returncode
    return _qm("start", VMID).returncode


def op_screenshot() -> int:
    qmp_screendump(QMP_SOCK, SCREEN_PPM)
    with open(SCREEN_PPM, "rb") as fh:
        png = ppm_to_png(fh.read())
    try:
        os.unlink(SCREEN_PPM)
    except OSError:
        pass
    sys.stdout.buffer.write(png)
    sys.stdout.buffer.flush()
    return 0


def dispatch(op: str, args: list[str]) -> int:
    if op == "status":
        return op_status()
    if op in ("start", "stop", "shutdown", "reset"):
        return _qm(op, VMID).returncode
    if op == "agent-ping":
        return _qm("agent", VMID, "ping").returncode
    if op == "agent-start":
        return op_agent_start()
    if op == "snapshots":
        return _qm("listsnapshot", VMID).returncode
    if op == "snapshot":
        return _qm("snapshot", VMID, args[0]).returncode
    if op == "delsnapshot":
        return _qm("delsnapshot", VMID, args[0]).returncode
    if op == "rollback":
        return op_rollback(args[0])
    if op == "screenshot":
        return op_screenshot()
    if op == "sendkey":
        qmp_send_keys(QMP_SOCK, args)
        return 0
    if op == "lease":
        return op_lease(args)
    raise ValueError(op)


def log(client: str, cmd: str, rc: int) -> None:
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write(f"{datetime.datetime.now().isoformat(timespec='seconds')} {client} {cmd!r} exit={rc}\n")
    except OSError:
        pass


def main(argv: list[str] | None = None) -> int:
    # Forced-command use passes the request in SSH_ORIGINAL_COMMAND; a root shell on the host can call it with argv.
    cmd = os.environ.get("SSH_ORIGINAL_COMMAND") or " ".join(shlex.quote(a) for a in (argv or []))
    client = (os.environ.get("SSH_CLIENT") or "-").split()[0]
    try:
        op, args = parse_command(cmd)
    except ValueError as e:
        sys.stderr.write(f"winbench-gate: {e}\n{USAGE}")
        log(client, cmd, 2)
        return 2
    try:
        load_conf()
        rc = dispatch(op, args)
    except Exception as e:  # noqa: BLE001 - report any failure as text, never a traceback to the client
        sys.stderr.write(f"winbench-gate: {op} failed: {e}\n")
        rc = 1
    if not (op == "lease" and args[0] in ("beat", "status") and rc == 0):  # heartbeats would flood the log
        log(client, cmd, rc)
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

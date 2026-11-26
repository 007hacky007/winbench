"""Which client session may use the VM: a lease held on the host gate (`winbench-gate lease ...`).

One MCP server process = one session. Before a VM tool runs, the session must hold the lease; the first call takes it
automatically when the VM is free, otherwise the session joins the host's FIFO queue and the call fails with who holds
the VM and how to wait. While a session holds or waits, a background thread heartbeats every BEAT_S seconds (telling
the host whether a VM tool ran since the last beat), so the host can drop sessions that died or sat idle past their
idle limit; see winbench_gate.lease_apply for the rules.
"""

import json
import logging
import os
import re
import threading
import time
import uuid

from .gate import GateError

log = logging.getLogger("winbench.lease")

BEAT_S = 30
FRESH_S = 45  # a cached "holder" older than this is re-checked with the host before a tool runs
DEFAULT_IDLE_MIN = 15
MAX_IDLE_MIN = 240


class LeaseBusy(Exception):
    """This session does not hold the lease; the message says who does and what to do."""


class LeaseUnavailable(Exception):
    """The host gate cannot answer lease requests (outdated winbench-gate, gate down)."""


def sanitize_label(text: str | None) -> str:
    s = re.sub(r"[^A-Za-z0-9._@:+-]+", "_", (text or "").strip()).strip("_")
    return (s or "session")[:60]


def default_label() -> str:
    env = os.environ.get("WINBENCH_SESSION_LABEL")
    if env:
        return sanitize_label(env)
    return sanitize_label(f"{os.path.basename(os.getcwd()) or 'session'}@{os.getpid()}")


def _mins(seconds: int) -> str:
    return f"{seconds // 60} min" if seconds >= 60 else f"{seconds} s"


def describe_view(v: dict) -> str:
    lines = []
    h = v.get("holder")
    if v.get("you") == "holder":
        lines.append(f"you hold the VM (for {_mins(h['held_s'])}, released automatically after {_mins(h['idle_limit_s'])} without VM tool use)")
    elif h:
        lines.append(
            f"held by {h['label']} for {_mins(h['held_s'])}, last VM activity {_mins(h['idle_s'])} ago "
            f"(auto-release after {_mins(h['idle_limit_s'])} idle)"
        )
    else:
        lines.append("the VM is free")
    if v.get("you") == "queued":
        lines.append(f"you are #{v['position']} in the queue")
    q = v.get("queue") or []
    if q:
        lines.append("queue: " + ", ".join(f"{i + 1}. {e['label']} (waiting {_mins(e['waiting_s'])})" for i, e in enumerate(q)))
    if v.get("ended") and v.get("you") == "none":
        lines.append(f"your previous lease ended {_mins(v['ended']['ago_s'])} ago: {v['ended']['reason']}")
    return "\n".join(lines)


class Lease:
    def __init__(self, gate_factory, label: str | None = None, enabled: bool = True):
        self._gate_factory = gate_factory
        self.sid = uuid.uuid4().hex[:16]
        self.label = sanitize_label(label) if label else default_label()
        self.idle_s = DEFAULT_IDLE_MIN * 60
        self.enabled = enabled
        self.role = "none"
        self.view: dict | None = None
        self.checked = 0.0
        self._used = False
        self._last_end: dict | None = None  # why our previous lease ended, for the regain warning
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # ---- host calls -------------------------------------------------------
    def _call(self, *args: str) -> dict:
        try:
            out = self._gate_factory().run("lease", *args, timeout=30)
        except GateError as e:
            if "unknown op" in str(e) or "usage:" in str(e):
                raise LeaseUnavailable(
                    "the host gate does not know the lease op yet: run scripts/install-host.sh to update winbench-gate "
                    "(or set WINBENCH_LEASE=off for a single-session setup)"
                ) from None
            raise
        try:
            view = json.loads(out.strip().splitlines()[-1])
        except (ValueError, IndexError):
            raise LeaseUnavailable(f"unexpected lease reply from the host: {out[:200]!r}") from None
        with self._lock:
            self.view = view
            self.role = view.get("you", "none")
            self.checked = time.monotonic()
            if self.role == "none" and view.get("ended"):
                self._last_end = view["ended"]
        if self.role != "none":
            self._start_heartbeat()
        return view

    def acquire_once(self, steal: bool = False) -> dict:
        return self._call("steal" if steal else "acquire", self.sid, str(self.idle_s), self.label)

    def beat(self) -> dict:
        with self._lock:
            used, self._used = self._used, False
        try:
            return self._call("beat", self.sid, "1" if used else "0")
        except Exception:
            with self._lock:
                self._used = self._used or used
            raise

    def status(self) -> dict:
        if self.role != "none":
            return self.beat()
        return self._call("status")

    def release(self) -> dict:
        view = self._call("release", self.sid)
        self._stop.set()
        return view

    # ---- heartbeat --------------------------------------------------------
    def _start_heartbeat(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(target=self._heartbeat, name="winbench-lease", daemon=True)
            self._thread.start()

    def _heartbeat(self) -> None:
        while not self._stop.wait(BEAT_S):
            try:
                view = self.beat()
            except Exception as e:  # noqa: BLE001 - keep beating; the host drops us only after LEASE_BEAT_TTL
                log.warning("lease heartbeat failed: %s", e)
                continue
            if view.get("you") == "none":
                log.info("lease ended: %s", (view.get("ended") or {}).get("reason", "?"))
                return

    # ---- used by the tools --------------------------------------------------
    def regain_note(self, view: dict) -> str:
        """When this session holds the VM again after losing or releasing it: what happened in between."""
        if view.get("you") != "holder" or not view.get("held_before"):
            return ""
        ended = self._last_end
        self._last_end = None
        why = f" ({ended['reason']})" if ended else ""
        others = view.get("others_since") or []
        if others:
            return (
                f"\n[winbench WARNING: this session's earlier VM lease ended{why} and {', '.join(others)} used the VM "
                "since. Anything you set up before (started programs, files, windows, debugger sessions, snapshots) "
                "may be gone or changed, and the VM may have been rolled back: check its state (list_windows, "
                "processes, ls) before continuing.]"
            )
        if ended and ended.get("reason") != "released":
            return f"\n[winbench: this session's earlier VM lease had ended{why}; no other session used the VM meanwhile.]"
        return ""

    def ensure(self) -> str:
        """Return when this session holds the lease (taking it if the VM is free), with a note to show the model
        when it just regained the VM; raise LeaseBusy otherwise."""
        if not self.enabled:
            return ""
        with self._lock:
            if self.role == "holder" and time.monotonic() - self.checked < FRESH_S:
                self._used = True
                return ""
            was = self.role
            view = self.beat() if self.role == "holder" else self.acquire_once()
            ended = None
            if view.get("you") == "none" and was == "holder":
                ended = view.get("ended")
                view = self.acquire_once()  # lost it (expired or stolen): queue up again (or take it back if free)
            if view.get("you") == "holder":
                self._used = True
                return self.regain_note(view) if was != "holder" or ended else ""
            msg = self.busy_message(view, lost=(was == "holder"))
            if ended:
                msg += f"\nWhy it was lost: {ended['reason']}."
            raise LeaseBusy(msg)

    def busy_message(self, view: dict, lost: bool = False) -> str:
        head = "this session's VM lease was lost, so the call did NOT run" if lost else "the VM is in use by another session, so the call did NOT run"
        return (
            f"{head}.\n{describe_view(view)}\n"
            "You keep your place in the queue while this session runs. Wait with vm_lock(wait_s=...) or check with "
            "vm_lock_status, or do other work and retry. Use vm_lock(steal=true) only if the user tells you to."
        )

    def waiting_note(self) -> str:
        if not self.enabled or self.role != "holder" or not self.view:
            return ""
        n = len(self.view.get("queue") or [])
        if not n:
            return ""
        return f"\n[winbench: {n} other session(s) waiting for this VM; call vm_unlock as soon as you are done]"

    def wait(self, wait_s: float, steal: bool = False, poll_s: float = 5.0) -> dict:
        view = self.acquire_once(steal=steal)
        deadline = time.monotonic() + max(0.0, wait_s)
        while view.get("you") != "holder" and time.monotonic() < deadline:
            time.sleep(min(poll_s, max(0.1, deadline - time.monotonic())))
            view = self.beat()
            if view.get("you") == "none":
                view = self.acquire_once()
        if view.get("you") == "holder":
            with self._lock:
                self._used = True
        return view

    def wait_with_note(self, wait_s: float, steal: bool = False) -> tuple[dict, str]:
        was = self.role
        view = self.wait(wait_s, steal=steal)
        return view, (self.regain_note(view) if was != "holder" else "")

    def close(self) -> None:
        self._stop.set()
        if self.enabled and self.role != "none":
            try:
                self._call("release", self.sid)
            except Exception as e:  # noqa: BLE001
                log.warning("lease release at exit failed: %s", e)

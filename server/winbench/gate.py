"""Host gate (ssh <pve-host> <op>, restricted key) and the SSH tunnel to the in-VM agent."""

import logging
import os
import socket
import subprocess
import time

from . import config

log = logging.getLogger("winbench.gate")

GATE_HOST = config.GATE_HOST
TUNNEL_PORT = config.TUNNEL_PORT
AGENT_REMOTE = config.AGENT_REMOTE
TUNNEL_LOG = config.SHOTS_DIR.parent / "tunnel.log"  # ssh's stderr; never a pipe (a full pipe would wedge ssh)


class GateError(Exception):
    pass


def ssh_base(key: str) -> list[str]:
    """ssh invocation that ignores the user's config and agent: only the gate key is ever offered."""
    return [
        "ssh", "-F", "/dev/null",
        "-o", "BatchMode=yes",
        "-o", "IdentitiesOnly=yes",
        "-o", "IdentityAgent=none",
        "-o", "ConnectTimeout=10",
        "-o", "ServerAliveInterval=15",
        "-o", "ServerAliveCountMax=3",
        "-i", str(key),
    ]


class Gate:
    def __init__(self, host: str | None = None, prefix: str | None = None, key: str | None = None):
        self.host = host or config.GATE_HOST
        self.prefix = config.GATE_PREFIX if prefix is None else prefix
        self.key = str(key or config.GATE_KEY)

    def build_cmd(self, op: str, args: tuple[str, ...]) -> list[str]:
        cmd = ssh_base(self.key) + [self.host]
        if self.prefix:
            cmd.append(self.prefix)
        return cmd + [op, *args]

    def _run(self, op: str, args: tuple[str, ...], timeout: int) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(self.build_cmd(op, args), capture_output=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise GateError(f"gate {op} timed out after {timeout}s") from None
        except OSError as e:
            raise GateError(f"cannot run ssh: {e}") from None

    def run(self, op: str, *args: str, timeout: int = 90) -> str:
        r = self._run(op, args, timeout)
        if r.returncode != 0:
            err = (r.stderr or b"").decode("utf-8", errors="replace").strip()
            raise GateError(f"gate {op} failed (exit {r.returncode}): {err}")
        return (r.stdout or b"").decode("utf-8", errors="replace")

    def screenshot_png(self, timeout: int = 60) -> bytes:
        r = self._run("screenshot", (), timeout)
        if r.returncode != 0 or not r.stdout.startswith(b"\x89PNG"):
            err = (r.stderr or b"").decode("utf-8", errors="replace").strip()
            raise GateError(f"gate screenshot failed (exit {r.returncode}): {err}")
        return r.stdout


class Tunnel:
    def __init__(self, host: str | None = None, local_port: int = TUNNEL_PORT, remote: str = AGENT_REMOTE, key: str | None = None):
        self.host = host or config.GATE_HOST
        self.local_port = local_port
        self.remote = remote
        self.key = str(key or config.GATE_KEY)
        self._proc: subprocess.Popen | None = None
        self.fresh = False  # True right after ensure() started a new ssh: the far end has not been proven yet

    def ssh_argv(self) -> list[str]:
        return ssh_base(self.key) + ["-N", "-o", "ExitOnForwardFailure=yes", "-L", f"127.0.0.1:{self.local_port}:{self.remote}", self.host]

    def is_up(self) -> bool:
        try:
            with socket.create_connection(("127.0.0.1", self.local_port), timeout=0.5):
                return True
        except OSError:
            return False

    def ensure(self, wait_s: float = 8) -> bool:
        if self.is_up():
            return True
        self.stop()
        self.fresh = True
        log.info("starting tunnel %s", " ".join(self.ssh_argv()))
        try:
            TUNNEL_LOG.parent.mkdir(parents=True, exist_ok=True)
            errlog = open(TUNNEL_LOG, "ab", buffering=0)
            if TUNNEL_LOG.stat().st_size > 1_000_000:
                errlog.close()
                errlog = open(TUNNEL_LOG, "wb", buffering=0)
        except OSError:
            errlog = open(os.devnull, "wb")
        with errlog:
            self._proc = subprocess.Popen(
                self.ssh_argv(), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=errlog, start_new_session=True
            )
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            if self.is_up():
                return True
            if self._proc.poll() is not None:
                log.warning("tunnel ssh exited %s (see %s)", self._proc.returncode, TUNNEL_LOG)
                self._proc = None
                return False
            time.sleep(0.2)
        return self.is_up()

    def stop(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self._proc.kill()
        self._proc = None

"""Persistent console processes (cdb, REPLs) with send/read semantics."""

import re
import subprocess
import sys
import threading
import time

import psutil

IS_WIN = sys.platform == "win32"
MAX_BUFFER = 256 * 1024


class ProcSession:
    def __init__(self, argv, cwd: str | None = None, env: dict | None = None, shell_string: bool = False):
        """argv: a list, or (shell_string=True) one command-line string: on Windows passed to CreateProcess as is,
        elsewhere run through /bin/sh -c (tests only)."""
        self.argv = argv
        flags = subprocess.CREATE_NEW_PROCESS_GROUP if IS_WIN else 0
        cmd = argv
        if shell_string and not IS_WIN:
            cmd = ["/bin/sh", "-c", argv]
        self.proc = subprocess.Popen(
            cmd,
            cwd=cwd or None,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=0,
            creationflags=flags,
        )
        self.pid = self.proc.pid
        self._buf = bytearray()
        self._cond = threading.Condition()
        self._eof = False
        self._reader = threading.Thread(target=self._pump, name=f"session-{self.pid}", daemon=True)
        self._reader.start()

    # ---- internals -----------------------------------------------------
    def _pump(self) -> None:
        stream = self.proc.stdout
        assert stream is not None
        while True:
            chunk = stream.read1(65536) if hasattr(stream, "read1") else stream.read(1)
            if not chunk:
                break
            with self._cond:
                self._buf.extend(chunk)
                if len(self._buf) > MAX_BUFFER:
                    del self._buf[: len(self._buf) - MAX_BUFFER]
                self._cond.notify_all()
        with self._cond:
            self._eof = True
            self._cond.notify_all()

    def _take(self) -> str:
        data = bytes(self._buf)
        self._buf.clear()
        return data.decode("utf-8", errors="replace")

    # ---- api -----------------------------------------------------------
    @property
    def alive(self) -> bool:
        return self.proc.poll() is None

    def read(self, timeout: float = 0.5) -> str:
        deadline = time.monotonic() + timeout
        with self._cond:
            while not self._buf and not self._eof:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._cond.wait(remaining)
            return self._take()

    def send(self, text: str, until: str | None = None, timeout: float = 60) -> dict:
        """Write text, then collect output that arrives AFTER the write until `until` matches. Output that was already
        buffered (e.g. a prompt from a breakpoint that hit after an earlier call timed out) is returned separately
        as `earlier` and never satisfies `until`."""
        with self._cond:
            earlier = self._take() if self._buf else ""
        if self.alive and self.proc.stdin is not None:
            try:
                self.proc.stdin.write(text.encode("utf-8"))
                self.proc.stdin.flush()
            except (BrokenPipeError, OSError):
                pass
        pattern = re.compile(until, re.M) if until else None
        deadline = time.monotonic() + timeout
        collected = ""
        matched = False
        with self._cond:
            while True:
                if self._buf:
                    collected += self._take()
                    if pattern is not None and pattern.search(collected):
                        matched = True
                        break
                if self._eof or (pattern is None and collected):
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._cond.wait(min(remaining, 0.05))
        if len(collected) > MAX_BUFFER:
            collected = collected[-MAX_BUFFER:]
        return {"output": collected, "matched": matched, "alive": self.alive, "earlier": earlier}

    def close(self, text: str | None = None, timeout: float = 5) -> dict:
        if text and self.alive and self.proc.stdin is not None:
            try:
                self.proc.stdin.write(text.encode("utf-8"))
                self.proc.stdin.flush()
            except (BrokenPipeError, OSError):
                pass
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=timeout if text else 1)
        except subprocess.TimeoutExpired:
            self._kill_tree()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        return {"exit": self.proc.returncode}

    def _kill_tree(self) -> None:
        try:
            parent = psutil.Process(self.pid)
            procs = parent.children(recursive=True) + [parent]
        except psutil.NoSuchProcess:
            return
        for p in procs:
            try:
                p.kill()
            except psutil.NoSuchProcess:
                pass


class SessionStore:
    def __init__(self, limit: int = 4):
        self.limit = limit
        self._sessions: dict[str, ProcSession] = {}
        self._next = 1
        self._lock = threading.Lock()

    def open(self, argv, cwd: str | None = None, env: dict | None = None, shell_string: bool = False) -> str:
        with self._lock:
            self._reap()
            if len(self._sessions) >= self.limit:
                raise RuntimeError(f"too many sessions ({self.limit}); close one first")
            sid = f"s{self._next}"
            self._next += 1
            self._sessions[sid] = ProcSession(argv, cwd=cwd, env=env, shell_string=shell_string)
            return sid

    def _reap(self) -> None:
        for sid, s in list(self._sessions.items()):
            if not s.alive:
                s.close()
                del self._sessions[sid]

    def get(self, sid: str) -> ProcSession:
        try:
            return self._sessions[sid]
        except KeyError:
            raise KeyError(f"unknown session {sid}") from None

    def close(self, sid: str, text: str | None = None) -> dict:
        s = self.get(sid)
        r = s.close(text)
        with self._lock:
            self._sessions.pop(sid, None)
        return r

    def close_all(self) -> None:
        for sid in list(self._sessions):
            try:
                self.close(sid)
            except KeyError:
                pass

    def list(self) -> list[dict]:
        return [{"sid": sid, "pid": s.pid, "alive": s.alive, "argv": s.argv} for sid, s in self._sessions.items()]

"""Single desktop worker thread, supervised.

All UI Automation, input and screenshot work runs on one thread so COM is initialised once (STA) and UI actions
are serialised. A UI call can block for good (UI Automation on a window whose process is stopped under the
debugger never answers), so a call that times out abandons its thread: a replacement thread is started, runs
the init again (fresh COM / UIA objects) and takes over the queue. The stuck thread is left to finish or die
on its own; it never gets new work.
"""

import logging
import queue
import threading
import traceback
from concurrent.futures import Future
from typing import Any, Callable

log = logging.getLogger("winbench.worker")

_STOP = object()


class _Loop(threading.Thread):
    def __init__(self, init: Callable[[], None] | None, name: str):
        super().__init__(name=name, daemon=True)
        self._init = init
        self.q: queue.Queue = queue.Queue()
        self.ready = threading.Event()
        self.last_error: str | None = None
        self.init_error: str | None = None

    def run(self) -> None:
        if self._init is not None:
            try:
                self._init()
            except Exception:  # noqa: BLE001
                self.init_error = traceback.format_exc()
                log.error("worker init failed:\n%s", self.init_error)
        self.ready.set()
        while True:
            item = self.q.get()
            if item is _STOP:
                return
            fn, args, kwargs, fut = item
            if not fut.set_running_or_notify_cancel():
                continue  # the caller gave up while this was still queued
            try:
                result = fn(*args, **kwargs)
            except BaseException as e:  # noqa: BLE001
                self.last_error = f"{type(e).__name__}: {e}"
                if not fut.done():
                    fut.set_exception(e)
            else:
                if not fut.done():
                    fut.set_result(result)


class Worker:
    def __init__(self, init: Callable[[], None] | None = None):
        self._init = init
        self._loop: _Loop | None = None
        self._lock = threading.Lock()
        self.respawns = 0

    # ---- thread-like surface used by the server and the tests ----------
    def start(self) -> None:
        self._loop = _Loop(self._init, "desktop-worker")
        self._loop.start()

    def stop(self) -> None:
        if self._loop is not None:
            self._loop.q.put(_STOP)

    def is_alive(self) -> bool:
        return self._loop is not None and self._loop.is_alive()

    @property
    def ident(self) -> int | None:
        return self._loop.ident if self._loop is not None else None

    @property
    def last_error(self) -> str | None:
        return self._loop.last_error if self._loop is not None else None

    @property
    def init_error(self) -> str | None:
        return self._loop.init_error if self._loop is not None else None

    # ---- calls ----------------------------------------------------------
    def call(self, fn: Callable[..., Any], *args: Any, timeout: float = 120, **kwargs: Any) -> Any:
        loop = self._loop
        if loop is None or not loop.is_alive():
            raise RuntimeError("desktop worker is not running")
        fut: Future = Future()
        loop.q.put((fn, args, kwargs, fut))
        try:
            return fut.result(timeout=timeout)
        except TimeoutError:
            started = not fut.cancel()  # a queued item is dropped here; a running one is stuck in fn
            self._replace(loop, fn if started else None)
            raise TimeoutError(f"desktop operation timed out after {timeout}s") from None

    def _replace(self, stuck: _Loop, fn: Callable[..., Any] | None) -> None:
        """Start a fresh thread and hand it everything still queued on the stuck one."""
        with self._lock:
            if stuck is not self._loop:
                return  # another timed-out caller already replaced it
            self.respawns += 1
            what = getattr(fn, "__name__", None) or repr(fn) if fn is not None else "an earlier call"
            log.warning("desktop worker stuck in %s; starting replacement thread #%d", what, self.respawns)
            fresh = _Loop(self._init, f"desktop-worker-{self.respawns}")
            fresh.start()
            fresh.ready.wait(timeout=30)
            while True:
                try:
                    item = stuck.q.get_nowait()
                except queue.Empty:
                    break
                if item is not _STOP:
                    fresh.q.put(item)
            stuck.q.put(_STOP)  # if it ever unsticks, it exits instead of taking new work
            self._loop = fresh

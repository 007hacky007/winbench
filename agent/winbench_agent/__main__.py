"""winbench agent entry point: python -m winbench_agent (run as the logged-on admin)."""

import ctypes
import getpass
import logging
import logging.handlers
import os
import socket
import subprocess
import sys
import threading
import time

from . import config, debug, files, inputs, procs, screen, uia
from .server import Registry, make_server
from .worker import Worker

log = logging.getLogger("winbench")


def build_registry() -> Registry:
    reg = Registry()
    desktop = {
        "screen_describe": uia.describe,
        "screen_ocr": screen.ocr,
        "screenshot": screen.screenshot,
        "list_windows": uia.list_windows,
        "wait_for": uia.wait_for,
        "ui_click": uia.ui_click,
        "ui_invoke": uia.ui_invoke,
        "ui_set_value": uia.ui_set_value,
        "focus_window": uia.focus_window,
        "move_window": uia.move_window,
        "ui_scroll": uia.ui_scroll,
        "close_window": uia.close_window,
        "mouse": inputs.mouse,
        "keys": inputs.press,
        "type_text": inputs.type_text,
    }
    plain = {
        "run": procs.run,
        "start": procs.start,
        "processes": procs.processes,  # window titles are fetched through the worker with a short timeout (see main)
        "kill": procs.kill,
        "modules": procs.modules,
        "ls": files.ls,
        "read_text": files.read_text,
        "write_text": files.write_text,
        "delete": files.delete,
        "crashes": debug.crashes,
        "analyze_dump": debug.analyze_dump,
        "event_log": debug.event_log,
        "dbg_open": debug.dbg_open,
        "dbg_cmd": debug.dbg_cmd,
        "dbg_close": debug.dbg_close,
        "dbg_sessions": debug.dbg_sessions,
        "restart": restart,
    }
    for name, fn in desktop.items():
        reg.register(name, fn, desktop=True)
    for name, fn in plain.items():
        reg.register(name, fn)
    return reg


def restart() -> dict:
    """Exit this process and have the Scheduled Task start a fresh, supervised instance (used after code updates)."""

    def _go():
        time.sleep(0.5)
        debug.SESSIONS.close_all()
        subprocess.Popen(
            procs.agent_respawn_argv(sys.executable),
            cwd=os.getcwd(),
            creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW,
            close_fds=True,
        )
        os._exit(0)

    threading.Thread(target=_go, daemon=True).start()
    return {"restarting": True}


def apply_user_prefs() -> None:
    import winreg

    try:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Control Panel\Desktop") as k:
            winreg.SetValueEx(k, "ScreenSaveActive", 0, winreg.REG_SZ, "0")
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Sysinternals") as k:
            winreg.SetValueEx(k, "EulaAccepted", 0, winreg.REG_DWORD, 1)
    except OSError as e:
        log.warning("user prefs: %s", e)


def health_extra() -> dict:
    sid = ctypes.c_uint32()
    ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(sid))
    u = ctypes.windll.user32
    return {
        "user": getpass.getuser(),
        "session": int(sid.value),
        "screen": f"{u.GetSystemMetrics(0)}x{u.GetSystemMetrics(1)}",
        "host": socket.gethostname(),
        "pid": os.getpid(),
        "dbg_sessions": len(debug.SESSIONS.list()),
        "defender": procs.current_defender_state(),
    }


def setup_logging() -> None:
    os.makedirs(config.BASE_DIR, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(config.LOG_PATH, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[handler])


def main() -> int:
    setup_logging()
    log.info("agent starting pid=%s cwd=%s", os.getpid(), os.getcwd())
    token = config.load_token()
    apply_user_prefs()
    worker = Worker(init=uia.init_desktop)
    worker.start()

    def titles_via_worker() -> dict[int, list[str]]:
        # processes() stays usable even when the desktop worker is stuck: titles just come back empty
        try:
            return worker.call(uia.window_titles_by_pid, timeout=5)
        except Exception:  # noqa: BLE001
            return {}

    procs.window_titles_by_pid = titles_via_worker
    registry = build_registry()
    server = None
    for _ in range(30):
        try:
            server = make_server(registry, token, worker, port=config.PORT, health_extra=health_extra)
            break
        except OSError as e:
            log.warning("bind failed (%s), retrying", e)
            time.sleep(0.5)
    if server is None:
        log.error("could not bind port %s", config.PORT)
        return 1
    log.info("listening on %s", config.PORT)
    try:
        server.serve_forever()
    finally:
        debug.SESSIONS.close_all()
    return 0


if __name__ == "__main__":
    sys.exit(main())

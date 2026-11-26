"""HTTP JSON API of the winbench agent (stdlib only).

GET  /health            no auth, liveness + basic facts
POST /rpc               {"method": str, "params": dict} -> {"ok": true, "result": ...} | {"ok": false, "error", "type"}
PUT  /file?path=<abs>   raw body streamed to <path> (atomic via .part), returns size + sha256
GET  /file?path=<abs>   raw stream, Content-Length + X-SHA256
"""

import hashlib
import hmac
import json
import logging
import os
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

log = logging.getLogger("winbench.server")

CHUNK = 1024 * 1024


class UnknownMethod(Exception):
    pass


class Registry:
    def __init__(self) -> None:
        self._methods: dict[str, tuple[Callable[..., Any], bool]] = {}

    def register(self, name: str, fn: Callable[..., Any], desktop: bool = False) -> None:
        self._methods[name] = (fn, desktop)

    def method(self, name: str | None = None, desktop: bool = False):
        def deco(fn: Callable[..., Any]) -> Callable[..., Any]:
            self.register(name or fn.__name__, fn, desktop)
            return fn

        return deco

    def names(self) -> list[str]:
        return sorted(self._methods)

    def lookup(self, name: str) -> tuple[Callable[..., Any], bool]:
        try:
            return self._methods[name]
        except KeyError:
            raise UnknownMethod(f"unknown method {name}") from None


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(CHUNK), b""):
            h.update(block)
    return h.hexdigest()


class Handler(BaseHTTPRequestHandler):
    server_version = "winbench-agent/0.1"
    protocol_version = "HTTP/1.1"

    # set on the server object by make_server
    registry: Registry
    token: str
    worker: Any
    health_extra: Callable[[], dict] | None
    started: float

    def log_message(self, fmt: str, *args: Any) -> None:
        log.debug("%s " + fmt, self.address_string(), *args)

    # ---- helpers -------------------------------------------------------
    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            return False
        return hmac.compare_digest(auth[7:].strip(), self.server.token)  # type: ignore[attr-defined]

    def _require_auth(self) -> bool:
        if self._authorized():
            return True
        self._drain_body()
        self._send_json(401, {"ok": False, "error": "unauthorized"})
        return False

    def _drain_body(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        while length > 0:
            chunk = self.rfile.read(min(CHUNK, length))
            if not chunk:
                break
            length -= len(chunk)

    def _query_path(self) -> str | None:
        qs = urllib.parse.urlparse(self.path).query
        path = urllib.parse.parse_qs(qs).get("path", [None])[0]
        return path or None

    # ---- routes --------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802
        route = urllib.parse.urlparse(self.path).path
        if route == "/health":
            return self._health()
        if route == "/file":
            if not self._require_auth():
                return
            return self._get_file()
        self._send_json(404, {"ok": False, "error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        route = urllib.parse.urlparse(self.path).path
        if route != "/rpc":
            self._drain_body()
            return self._send_json(404, {"ok": False, "error": "not found"})
        if not self._require_auth():
            return
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            req = json.loads(raw or b"{}")
            method = req["method"]
            params = req.get("params") or {}
            if not isinstance(method, str) or not isinstance(params, dict):
                raise ValueError("method must be a string and params an object")
        except (ValueError, KeyError, TypeError) as e:
            return self._send_json(400, {"ok": False, "error": f"bad request: {e}"})
        self._send_json(200, self._dispatch(method, params))

    def do_PUT(self) -> None:  # noqa: N802
        route = urllib.parse.urlparse(self.path).path
        if route != "/file":
            self._drain_body()
            return self._send_json(404, {"ok": False, "error": "not found"})
        if not self._require_auth():
            return
        self._put_file()

    # ---- implementations ----------------------------------------------
    def _health(self) -> None:
        srv = self.server
        payload: dict[str, Any] = {
            "ok": True,
            "uptime_s": round(time.time() - srv.started, 1),  # type: ignore[attr-defined]
            "methods": len(srv.registry.names()),  # type: ignore[attr-defined]
            "last_error": getattr(srv.worker, "last_error", None),  # type: ignore[attr-defined]
            "worker_init_error": getattr(srv.worker, "init_error", None),  # type: ignore[attr-defined]
            "worker_respawns": getattr(srv.worker, "respawns", 0),  # type: ignore[attr-defined]
        }
        if srv.health_extra:  # type: ignore[attr-defined]
            try:
                payload.update(srv.health_extra())  # type: ignore[attr-defined]
            except Exception as e:  # noqa: BLE001
                payload["health_extra_error"] = str(e)
        self._send_json(200, payload)

    def _dispatch(self, method: str, params: dict) -> dict:
        srv = self.server
        try:
            fn, desktop = srv.registry.lookup(method)  # type: ignore[attr-defined]
            if desktop:
                if srv.worker is None:  # type: ignore[attr-defined]
                    raise RuntimeError("no desktop worker")
                # worker timeout must outlast a method's own timeout (wait_for etc.)
                own = params.get("timeout")
                worker_timeout = float(params.pop("_timeout", 0) or 0) or max(120.0, float(own or 0) + 30.0)
                result = srv.worker.call(lambda: fn(**params), timeout=worker_timeout)  # type: ignore[attr-defined]
            else:
                result = fn(**params)
            return {"ok": True, "result": result}
        except Exception as e:  # noqa: BLE001
            log.warning("rpc %s failed: %s: %s", method, type(e).__name__, e)
            return {"ok": False, "error": str(e), "type": type(e).__name__}

    def _put_file(self) -> None:
        path = self._query_path()
        if not path:
            self._drain_body()
            return self._send_json(400, {"ok": False, "error": "missing path"})
        length = int(self.headers.get("Content-Length") or 0)
        part = path + ".part"
        h = hashlib.sha256()
        written = 0
        try:
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
            with open(part, "wb") as fh:
                remaining = length
                while remaining > 0:
                    chunk = self.rfile.read(min(CHUNK, remaining))
                    if not chunk:
                        raise IOError("client closed connection early")
                    fh.write(chunk)
                    h.update(chunk)
                    written += len(chunk)
                    remaining -= len(chunk)
            os.replace(part, path)
        except Exception as e:  # noqa: BLE001
            try:
                os.unlink(part)
            except OSError:
                pass
            return self._send_json(500, {"ok": False, "error": f"write failed: {e}", "type": type(e).__name__})
        self._send_json(200, {"ok": True, "path": path, "size": written, "sha256": h.hexdigest()})

    def _get_file(self) -> None:
        path = self._query_path()
        if not path or not os.path.isfile(path):
            return self._send_json(404, {"ok": False, "error": "not found"})
        try:
            size = os.path.getsize(path)
            digest = _sha256_file(path)
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(size))
            self.send_header("X-SHA256", digest)
            self.end_headers()
            with open(path, "rb") as fh:
                for block in iter(lambda: fh.read(CHUNK), b""):
                    self.wfile.write(block)
        except OSError as e:
            self._send_json(500, {"ok": False, "error": f"read failed: {e}"})


class AgentServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def make_server(
    registry: Registry,
    token: str,
    worker: Any,
    port: int,
    host: str = "0.0.0.0",
    health_extra: Callable[[], dict] | None = None,
) -> ThreadingHTTPServer:
    server = AgentServer((host, port), Handler)
    server.registry = registry  # type: ignore[attr-defined]
    server.token = token  # type: ignore[attr-defined]
    server.worker = worker  # type: ignore[attr-defined]
    server.health_extra = health_extra  # type: ignore[attr-defined]
    server.started = time.time()  # type: ignore[attr-defined]
    return server

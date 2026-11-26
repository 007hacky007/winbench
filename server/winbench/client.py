"""HTTP client for the in-VM agent (stdlib only)."""

import hashlib
import http.client
import json
import os
import socket
import urllib.parse
from typing import Any

CHUNK = 1024 * 1024


class AgentError(Exception):
    """The agent handled the request and reported a failure."""

    def __init__(self, message: str, type: str = "AgentError"):
        super().__init__(message)
        self.type = type


class AgentUnreachable(Exception):
    """No usable answer from the agent (connection, timeout, auth)."""


class AgentClient:
    def __init__(self, base_url: str, token: str, timeout: float = 120):
        u = urllib.parse.urlparse(base_url)
        self.host = u.hostname or "127.0.0.1"
        self.port = u.port or 80
        self.token = token
        self.timeout = timeout

    def _conn(self, timeout: float | None = None) -> http.client.HTTPConnection:
        return http.client.HTTPConnection(self.host, self.port, timeout=timeout or self.timeout)

    def _headers(self, extra: dict | None = None) -> dict:
        h = {"Authorization": f"Bearer {self.token}"}
        if extra:
            h.update(extra)
        return h

    def _request(self, method: str, path: str, body=None, headers=None, timeout=None):
        conn = self._conn(timeout)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            data = resp.read()
        except (OSError, socket.timeout, http.client.HTTPException) as e:
            conn.close()
            raise AgentUnreachable(f"{type(e).__name__}: {e}") from None
        conn.close()
        if resp.status == 401:
            raise AgentError("agent rejected the token (401): the token on the Mac and in the VM differ", type="AuthError")
        return resp.status, data, dict(resp.getheaders())

    def health(self) -> dict:
        status, data, _ = self._request("GET", "/health", timeout=5)
        if status != 200:
            raise AgentUnreachable(f"health returned {status}")
        return json.loads(data)

    def rpc(self, method: str, **params: Any) -> Any:
        timeout = params.pop("_client_timeout", None) or self.timeout
        body = json.dumps({"method": method, "params": params}).encode("utf-8")
        status, data, _ = self._request(
            "POST", "/rpc", body=body, headers=self._headers({"Content-Type": "application/json"}), timeout=timeout
        )
        if status != 200:
            raise AgentUnreachable(f"rpc {method} returned HTTP {status}: {data[:200]!r}")
        reply = json.loads(data)
        if not reply.get("ok"):
            raise AgentError(str(reply.get("error", "unknown error")), type=str(reply.get("type", "AgentError")))
        return reply.get("result")

    def put_file(self, local_path: str, remote_path: str) -> dict:
        abs_path = os.path.abspath(local_path)
        if not os.path.isfile(abs_path):
            hint = ""
            if not os.path.isabs(local_path):
                hint = f" (relative paths are resolved against the MCP server's working directory {os.getcwd()}; pass an absolute path)"
            raise AgentError(f"local file not found: {abs_path}{hint}", type="LocalError")
        local_path = abs_path
        size = os.path.getsize(local_path)
        h = hashlib.sha256()
        with open(local_path, "rb") as fh:
            for block in iter(lambda: fh.read(CHUNK), b""):
                h.update(block)
        local_sha = h.hexdigest()
        q = urllib.parse.quote(remote_path, safe="")
        with open(local_path, "rb") as fh:
            status, data, _ = self._request(
                "PUT", f"/file?path={q}", body=fh, headers=self._headers({"Content-Length": str(size)}), timeout=max(self.timeout, 600)
            )
        if status != 200:
            raise AgentError(f"upload failed: HTTP {status} {data[:300]!r}", type="UploadError")
        reply = json.loads(data)
        if not reply.get("ok"):
            raise AgentError(str(reply.get("error")), type=str(reply.get("type", "UploadError")))
        if reply.get("sha256") != local_sha:
            raise AgentError("sha256 mismatch after upload", type="UploadError")
        reply["local_sha256"] = local_sha
        return reply

    def get_file(self, remote_path: str, local_path: str) -> dict:
        q = urllib.parse.quote(remote_path, safe="")
        # open the local target first: a local problem (directory, permissions) is a LocalError, not "agent unreachable"
        try:
            os.makedirs(os.path.dirname(os.path.abspath(local_path)), exist_ok=True)
            out = open(local_path, "wb")
        except OSError as e:
            raise AgentError(f"cannot write {local_path}: {e}", type="LocalError") from None
        conn = self._conn(max(self.timeout, 600))
        try:
            conn.request("GET", f"/file?path={q}", headers=self._headers())
            resp = conn.getresponse()
            if resp.status == 401:
                raise AgentError("agent rejected the token (401)", type="AuthError")
            if resp.status != 200:
                data = resp.read()
                try:
                    err = json.loads(data).get("error", data.decode("utf-8", "replace"))
                except ValueError:
                    err = data.decode("utf-8", "replace")
                raise AgentError(f"download failed: {err}", type="DownloadError")
            expected = resp.getheader("X-SHA256")
            h = hashlib.sha256()
            size = 0
            with out:
                for block in iter(lambda: resp.read(CHUNK), b""):
                    out.write(block)
                    h.update(block)
                    size += len(block)
        except (socket.timeout, http.client.HTTPException, ConnectionError) as e:
            raise AgentUnreachable(f"{type(e).__name__}: {e}") from None
        except OSError as e:
            raise AgentError(f"local write failed: {e}", type="LocalError") from None
        finally:
            conn.close()
            if not out.closed:
                out.close()
        if expected and expected != h.hexdigest():
            raise AgentError("sha256 mismatch after download", type="DownloadError")
        return {"local_path": local_path, "size": size, "sha256": h.hexdigest()}

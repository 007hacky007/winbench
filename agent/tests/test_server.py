import hashlib
import http.client
import json
import os
import threading

import pytest

from winbench_agent.server import Registry, make_server
from winbench_agent.worker import Worker

TOKEN = "s3cret"


@pytest.fixture(scope="module")
def worker():
    w = Worker()
    w.start()
    yield w
    w.stop()


@pytest.fixture(scope="module")
def srv(worker):
    reg = Registry()
    reg.register("echo", lambda **p: p)

    def boom():
        raise RuntimeError("bad")

    reg.register("boom", boom)
    reg.register("where", lambda: threading.get_ident(), desktop=True)
    reg.register("waitish", lambda timeout=1, text=None: {"timeout": timeout, "text": text}, desktop=True)
    server = make_server(reg, TOKEN, worker, port=0, host="127.0.0.1", health_extra=lambda: {"user": "tester"})
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    yield server
    server.shutdown()


def _conn(srv):
    return http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)


def _headers(token):
    h = {"Content-Type": "application/json"}
    if token is not None:
        h["Authorization"] = f"Bearer {token}"
    return h


def rpc_raw(srv, method, params, token=TOKEN):
    c = _conn(srv)
    c.request("POST", "/rpc", body=json.dumps({"method": method, "params": params}), headers=_headers(token))
    r = c.getresponse()
    body = r.read()
    c.close()
    return r.status, body


def rpc(srv, method, params, token=TOKEN):
    status, body = rpc_raw(srv, method, params, token)
    assert status == 200, body
    return json.loads(body)


def test_health_no_auth(srv):
    c = _conn(srv)
    c.request("GET", "/health")
    r = c.getresponse()
    d = json.loads(r.read())
    assert r.status == 200 and d["ok"] is True
    assert d["methods"] == 4 and d["user"] == "tester" and "uptime_s" in d


def test_rpc_requires_token(srv):
    assert rpc_raw(srv, "echo", {}, token="wrong")[0] == 401
    assert rpc_raw(srv, "echo", {}, token=None)[0] == 401


def test_rpc_echo(srv):
    d = rpc(srv, "echo", {"a": 1})
    assert d == {"ok": True, "result": {"a": 1}}


def test_rpc_unknown_method(srv):
    d = rpc(srv, "nope", {})
    assert d["ok"] is False and d["type"] == "UnknownMethod" and "nope" in d["error"]


def test_rpc_exception_wrapped(srv):
    d = rpc(srv, "boom", {})
    assert d == {"ok": False, "error": "bad", "type": "RuntimeError"}


def test_rpc_bad_json_400(srv):
    c = _conn(srv)
    c.request("POST", "/rpc", body=b"{nope", headers=_headers(TOKEN))
    assert c.getresponse().status == 400


def test_desktop_method_runs_on_worker(srv, worker):
    assert rpc(srv, "where", {})["result"] == worker.ident


def test_desktop_method_with_timeout_param(srv):
    d = rpc(srv, "waitish", {"timeout": 7, "text": "x"})
    assert d == {"ok": True, "result": {"timeout": 7, "text": "x"}}


def _put(srv, path, data, token=TOKEN):
    c = _conn(srv)
    c.request("PUT", f"/file?path={path}", body=data, headers={"Authorization": f"Bearer {token}"} if token else {})
    r = c.getresponse()
    body = r.read()
    c.close()
    return r.status, body


def _get(srv, path, token=TOKEN):
    c = _conn(srv)
    c.request("GET", f"/file?path={path}", headers={"Authorization": f"Bearer {token}"} if token else {})
    r = c.getresponse()
    body = r.read()
    headers = dict(r.getheaders())
    c.close()
    return r.status, body, headers


def test_put_file_roundtrip_sha256(srv, tmp_path):
    data = os.urandom(5 * 1024 * 1024)
    dst = tmp_path / "sub" / "big.bin"
    status, body = _put(srv, dst, data)
    r = json.loads(body)
    assert status == 200 and r["ok"] is True
    assert r["size"] == len(data) and r["sha256"] == hashlib.sha256(data).hexdigest()
    assert dst.read_bytes() == data
    assert not (tmp_path / "sub" / "big.bin.part").exists()
    status, got, headers = _get(srv, dst)
    assert status == 200 and got == data
    assert headers["X-SHA256"] == r["sha256"] and int(headers["Content-Length"]) == len(data)


def test_get_file_missing_404(srv, tmp_path):
    assert _get(srv, tmp_path / "nope.bin")[0] == 404


def test_file_requires_token(srv, tmp_path):
    assert _put(srv, tmp_path / "x", b"1", token="bad")[0] == 401
    assert _get(srv, tmp_path / "x", token=None)[0] == 401
    assert not (tmp_path / "x").exists()


def test_health_reports_worker_respawns(srv):
    c = _conn(srv)
    c.request("GET", "/health")
    body = json.loads(c.getresponse().read())
    c.close()
    assert body["worker_respawns"] == 0

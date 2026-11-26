import hashlib
import os
import threading

import pytest

from winbench.client import AgentClient, AgentError, AgentUnreachable
from winbench_agent.server import Registry, make_server
from winbench_agent.worker import Worker

TOKEN = "tok"


@pytest.fixture(scope="module")
def server_url():
    reg = Registry()
    reg.register("echo", lambda **p: p)

    def boom():
        raise RuntimeError("bad")

    reg.register("boom", boom)
    w = Worker()
    w.start()
    srv = make_server(reg, TOKEN, w, port=0, host="127.0.0.1")
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    w.stop()


@pytest.fixture
def client(server_url):
    return AgentClient(server_url, TOKEN)


def test_health(client):
    assert client.health()["ok"] is True


def test_rpc_ok(client):
    assert client.rpc("echo", a=1) == {"a": 1}


def test_rpc_agent_error_has_type(client):
    with pytest.raises(AgentError) as e:
        client.rpc("boom")
    assert e.value.type == "RuntimeError" and "bad" in str(e.value)


def test_rpc_bad_token_is_auth_error_not_unreachable(server_url):
    with pytest.raises(AgentError) as e:
        AgentClient(server_url, "nope").rpc("echo")
    assert e.value.type == "AuthError"


def test_get_file_local_write_failure_is_local_error(client, tmp_path):
    src = tmp_path / "s.bin"
    src.write_bytes(b"x")
    with pytest.raises(AgentError) as e:
        client.get_file(str(src), str(tmp_path))  # target is a directory
    assert e.value.type == "LocalError"


def test_rpc_connection_refused_raises_unreachable():
    with pytest.raises(AgentUnreachable):
        AgentClient("http://127.0.0.1:1", "t", timeout=1).rpc("echo")


def test_put_file_streams_large_file(client, tmp_path):
    src = tmp_path / "big.exe"
    src.write_bytes(os.urandom(50 * 1024 * 1024))
    dst = tmp_path / "out" / "big.exe"
    r = client.put_file(str(src), str(dst))
    assert r["size"] == 50 * 1024 * 1024
    assert r["sha256"] == hashlib.sha256(src.read_bytes()).hexdigest()
    assert dst.read_bytes() == src.read_bytes()


def test_get_file_verifies_sha(client, tmp_path):
    src = tmp_path / "s.bin"
    src.write_bytes(b"x" * 1000)
    out = tmp_path / "d.bin"
    r = client.get_file(str(src), str(out))
    assert r["sha256"] == hashlib.sha256(b"x" * 1000).hexdigest()
    assert r["size"] == 1000 and out.read_bytes() == b"x" * 1000


def test_get_file_missing_raises_agent_error(client, tmp_path):
    with pytest.raises(AgentError, match="not found"):
        client.get_file(str(tmp_path / "nope"), str(tmp_path / "o"))


def test_put_file_missing_local_file_is_local_error(client, tmp_path):
    missing = str(tmp_path / "nope.exe")
    with pytest.raises(AgentError) as ei:
        client.put_file(missing, "C:\\bench\\nope.exe")
    assert ei.value.type == "LocalError" and missing in str(ei.value)


def test_put_file_relative_path_error_names_the_absolute_path(client, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(AgentError) as ei:
        client.put_file("extracted/x.exe", "C:\\bench\\x.exe")
    assert ei.value.type == "LocalError"
    assert os.path.abspath("extracted/x.exe") in str(ei.value) and "absolute" in str(ei.value)

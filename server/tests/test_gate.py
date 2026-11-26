import subprocess

import pytest

from winbench.gate import Gate, GateError, Tunnel


SSH_BASE = ["ssh", "-F", "/dev/null", "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none",
            "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3", "-i", "/k/gate"]


def test_build_cmd_uses_only_the_gate_key_and_no_user_config():
    assert Gate("root@h", key="/k/gate").build_cmd("snapshot", ("clean",)) == SSH_BASE + ["root@h", "snapshot", "clean"]


def test_run_returns_stdout(monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, b"status: running\n", b""))
    assert Gate("root@h").run("status") == "status: running\n"


def test_run_raises_gate_error(monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 2, b"", b"usage: ..."))
    with pytest.raises(GateError, match="exit 2"):
        Gate("root@h").run("bogus")


def test_screenshot_png_returns_bytes(monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, b"\x89PNGxx", b""))
    assert Gate("root@h").screenshot_png() == b"\x89PNGxx"


def test_tunnel_is_up_false_on_closed_port():
    assert Tunnel(local_port=1).is_up() is False


def test_tunnel_ssh_argv_uses_only_the_gate_key():
    t = Tunnel(host="root@h", local_port=18765, remote="192.0.2.7:8765", key="/k/gate")
    assert t.ssh_argv() == SSH_BASE + ["-N", "-o", "ExitOnForwardFailure=yes", "-L", "127.0.0.1:18765:192.0.2.7:8765", "root@h"]


def test_gate_host_and_prefix_from_env(monkeypatch):
    monkeypatch.setenv("WINBENCH_GATE_HOST", "root@example")
    monkeypatch.setenv("WINBENCH_GATE_PREFIX", "/usr/local/sbin/winbench-gate")
    import importlib

    import winbench.config as cfg
    import winbench.gate as gate_mod

    importlib.reload(cfg)
    importlib.reload(gate_mod)
    try:
        g = gate_mod.Gate()
        assert g.build_cmd("status", ())[-3:] == ["root@example", "/usr/local/sbin/winbench-gate", "status"]
        assert gate_mod.Tunnel().ssh_argv()[-1] == "root@example"
    finally:
        monkeypatch.delenv("WINBENCH_GATE_HOST")
        monkeypatch.delenv("WINBENCH_GATE_PREFIX")
        importlib.reload(cfg)
        importlib.reload(gate_mod)


def test_tunnel_stderr_goes_to_a_log_file_not_a_pipe(monkeypatch, tmp_path):
    import subprocess as sp

    seen = {}

    class FakeProc:
        returncode = None
        stderr = None

        def poll(self):
            return None

    def fake_popen(argv, **kw):
        seen["stderr"] = kw.get("stderr")
        return FakeProc()

    monkeypatch.setattr(sp, "Popen", fake_popen)
    monkeypatch.setattr("winbench.gate.TUNNEL_LOG", tmp_path / "tunnel.log")
    t = Tunnel(host="root@h", local_port=1, key="/k")
    monkeypatch.setattr(t, "is_up", lambda: False)
    t.ensure(wait_s=0.1)
    assert seen["stderr"] is not sp.PIPE and hasattr(seen["stderr"], "write")


def test_settings_come_from_the_config_file_and_env_wins(monkeypatch, tmp_path):
    import importlib

    import winbench.config as cfg

    conf = tmp_path / "winbench.conf"
    conf.write_text(
        "# comment\nWINBENCH_PVE_HOST=root@pve.example.lan\nWINBENCH_VM_IP='192.0.2.5'\n"
        'WINBENCH_GATE_KEY="~/.ssh/bench"\nexport WINBENCH_TUNNEL_PORT=28765\n'
    )
    monkeypatch.setenv("WINBENCH_CONFIG", str(conf))
    monkeypatch.setenv("WINBENCH_AGENT_PORT", "9000")
    try:
        importlib.reload(cfg)
        assert cfg.GATE_HOST == "root@pve.example.lan"
        assert cfg.AGENT_REMOTE == "192.0.2.5:9000"
        assert str(cfg.GATE_KEY).endswith("/.ssh/bench") and "~" not in str(cfg.GATE_KEY)
        assert cfg.TUNNEL_PORT == 28765
        cfg.require_settings()
    finally:
        monkeypatch.delenv("WINBENCH_CONFIG")
        monkeypatch.delenv("WINBENCH_AGENT_PORT")
        importlib.reload(cfg)


def test_missing_settings_name_the_config_file(monkeypatch, tmp_path):
    import importlib

    import pytest

    import winbench.config as cfg

    monkeypatch.setenv("WINBENCH_CONFIG", str(tmp_path / "nothing.conf"))
    monkeypatch.delenv("WINBENCH_GATE_HOST", raising=False)
    for k in ("WINBENCH_PVE_HOST", "WINBENCH_VM_IP"):
        monkeypatch.delenv(k, raising=False)
    try:
        importlib.reload(cfg)
        with pytest.raises(RuntimeError, match=r"WINBENCH_PVE_HOST, WINBENCH_VM_IP.*nothing.conf"):
            cfg.require_settings()
    finally:
        monkeypatch.delenv("WINBENCH_CONFIG")
        importlib.reload(cfg)


def test_tunnel_fresh_is_false_when_the_port_already_answers():
    import socket

    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    try:
        t = Tunnel(local_port=srv.getsockname()[1])
        assert t.ensure() is True
        assert t.fresh is False
    finally:
        srv.close()


def test_tunnel_fresh_is_true_after_it_started_ssh(monkeypatch, tmp_path):
    class FakeProc:
        returncode = None

        def poll(self):
            return None

        def terminate(self):
            pass

        def wait(self, timeout=None):
            return 0

    ups = iter([False, True])
    monkeypatch.setattr(Tunnel, "is_up", lambda self: next(ups, True))
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: FakeProc())
    import winbench.gate as gate_mod

    monkeypatch.setattr(gate_mod, "TUNNEL_LOG", tmp_path / "tunnel.log")
    t = Tunnel(local_port=1)
    assert t.ensure() is True
    assert t.fresh is True

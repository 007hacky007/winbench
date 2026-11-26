import struct
import zlib

import pytest

import winbench_gate as g


@pytest.mark.parametrize(
    "cmd,exp",
    [
        ("status", ("status", [])),
        ("snapshot clean", ("snapshot", ["clean"])),
        ("rollback clean-2", ("rollback", ["clean-2"])),
        ("sendkey ctrl-alt-delete ret", ("sendkey", ["ctrl-alt-delete", "ret"])),
        ("  screenshot  ", ("screenshot", [])),
        ("agent-start", ("agent-start", [])),
    ],
)
def test_parse_ok(cmd, exp):
    assert g.parse_command(cmd) == exp


@pytest.mark.parametrize(
    "cmd",
    [
        "status; rm -rf /",
        "qm stop 105",
        "",
        "snapshot",
        "snapshot a b",
        "rollback ../x",
        "snapshot $(id)",
        "snapshot " + "a" * 41,
        "sendkey",
        "sendkey ctrl-alt-delete;reboot",
        "screenshot now",
        "status extra",
    ],
)
def test_parse_rejects_injection(cmd):
    with pytest.raises(ValueError):
        g.parse_command(cmd)


def test_parse_rejects_bad_snapshot_name():
    with pytest.raises(ValueError):
        g.parse_command("snapshot clean!")


def test_ppm_to_png_roundtrip():
    w, h = 3, 2
    px = bytes(range(w * h * 3))
    png = g.ppm_to_png(b"P6\n%d %d\n255\n" % (w, h) + px)
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    assert struct.unpack(">II", png[16:24]) == (w, h)
    idat_start = png.index(b"IDAT") + 4
    idat_len = struct.unpack(">I", png[idat_start - 8 : idat_start - 4])[0]
    raw = zlib.decompress(png[idat_start : idat_start + idat_len])
    assert raw == b"".join(b"\x00" + px[y * w * 3 : (y + 1) * w * 3] for y in range(h))


def test_main_unknown_op_exit_2(monkeypatch, capsys):
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", "bogus")
    monkeypatch.setattr(g, "LOG_PATH", "/dev/null")
    assert g.main([]) == 2
    assert "usage" in capsys.readouterr().err.lower()


def test_main_empty_command_exit_2(monkeypatch, capsys):
    monkeypatch.delenv("SSH_ORIGINAL_COMMAND", raising=False)
    monkeypatch.setattr(g, "LOG_PATH", "/dev/null")
    assert g.main([]) == 2
    assert "usage" in capsys.readouterr().err.lower()


def test_main_falls_back_to_argv(monkeypatch, capsys):
    monkeypatch.delenv("SSH_ORIGINAL_COMMAND", raising=False)
    monkeypatch.setattr(g, "LOG_PATH", "/dev/null")
    seen = {}
    monkeypatch.setattr(g, "dispatch", lambda op, args: seen.update(op=op, args=args) or 0)
    assert g.main(["snapshot", "clean"]) == 0
    assert seen == {"op": "snapshot", "args": ["clean"]}


def _cp(rc=0, out=""):
    import subprocess

    return subprocess.CompletedProcess(args=[], returncode=rc, stdout=out, stderr="")


def test_agent_start_runs_the_task_through_the_guest_agent(monkeypatch):
    calls = []
    monkeypatch.setattr(g, "_qm", lambda *a, capture=False: calls.append(a) or _cp(0))
    assert g.dispatch("agent-start", []) == 0
    assert calls == [("guest", "exec", "100", "--timeout", "30", "--", "schtasks", "/Run", "/TN", "winbench-agent")]


def test_status_reports_qemu_and_winbench_agents_separately(monkeypatch, capsys):
    def fake_qm(*a, capture=False):
        if a[0] == "status":
            return _cp(0, "status: running\nuptime: 5\npid: 1\nqmpstatus: running\nname: win11\n")
        return _cp(0)

    monkeypatch.setattr(g, "_qm", fake_qm)
    monkeypatch.setattr(g, "winbench_agent_alive", lambda: False)
    assert g.op_status() == 0
    lines = capsys.readouterr().out.splitlines()
    assert "status: running" in lines
    assert "qemu-agent: ok" in lines and "winbench-agent: down" in lines
    assert "agent: ok" not in lines


def test_conf_sets_vm_and_agent_address(gate_conf):
    g.load_conf()
    assert g.VMID == "100" and g.QMP_SOCK.endswith("/100.qmp") and g.AGENT_HEALTH_URL == "http://192.0.2.7:8765/health"


@pytest.mark.parametrize("body", ["WINBENCH_VMID=abc\nWINBENCH_VM_IP=192.0.2.7\n", "WINBENCH_VMID=1\nWINBENCH_VM_IP=x;id\n", ""])
def test_bad_conf_is_refused(tmp_path, body):
    p = tmp_path / "c.conf"
    p.write_text(body)
    with pytest.raises(ValueError):
        g.load_conf(str(p))


@pytest.mark.parametrize("name", ["clean", "pre-winbench"])
def test_delsnapshot_protected(name):
    with pytest.raises(ValueError):
        g.parse_command(f"delsnapshot {name}")
    assert g.parse_command("delsnapshot mytest") == ("delsnapshot", ["mytest"])

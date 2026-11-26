import asyncio
import base64

import pytest

from winbench import tools
from winbench.client import AgentError, AgentUnreachable
from winbench.gate import GateError
from mcp.server.mcpserver.exceptions import ToolError


class FakeClient:
    def __init__(self, results=None):
        self.results = results or {}
        self.calls = []

    def rpc(self, method, **params):
        params.pop("_client_timeout", None)  # client option, not an agent parameter (same as AgentClient.rpc)
        self.calls.append((method, params))
        v = self.results[method]
        if isinstance(v, Exception):
            raise v
        return v

    def health(self):
        return {"ok": True}

    def put_file(self, local, remote):
        return {"path": remote, "size": 3, "sha256": "ab"}

    def get_file(self, remote, local):
        return {"local_path": local, "size": 3, "sha256": "ab"}


class FailingClient(FakeClient):
    def __init__(self, exc):
        super().__init__()
        self.exc = exc

    def rpc(self, method, **params):
        raise self.exc


class FakeTunnel:
    fresh = False

    def __init__(self):
        self.stopped = False

    def ensure(self, wait_s=8):
        return True

    def stop(self):
        self.stopped = True


class FakeGate:
    def __init__(self, results=None):
        self.results = results or {}
        self.calls = []

    def run(self, op, *args, timeout=90):
        self.calls.append((op, args))
        v = self.results.get(op, "")
        if isinstance(v, Exception):
            raise v
        return v

    def screenshot_png(self):
        return b"\x89PNG\r\n\x1a\nfake"


def test_tool_error_text_when_unreachable(monkeypatch):
    monkeypatch.setattr(tools, "get_client", lambda: FailingClient(AgentUnreachable("connection refused")))
    monkeypatch.setattr(tools, "get_tunnel", lambda: FakeTunnel())
    monkeypatch.setattr(tools, "get_gate", lambda: FakeGate({
        "status": "status: running\nwinbench-agent: down\n",
        "agent-start": GateError("gate agent-start failed (exit 2): unknown op"),
    }))
    with pytest.raises(ToolError) as ei:
        tools.list_windows()
    out = str(ei.value)
    assert out.startswith("agent not reachable")
    assert "status: running" in out and "vm_reset" in out


def test_tool_error_text_when_unreachable_and_gate_down(monkeypatch):
    monkeypatch.setattr(tools, "get_client", lambda: FailingClient(AgentUnreachable("timeout")))
    monkeypatch.setattr(tools, "get_tunnel", lambda: FakeTunnel())
    monkeypatch.setattr(tools, "get_gate", lambda: FakeGate({"status": GateError("gate status failed (exit 255): no route")}))
    with pytest.raises(ToolError) as ei:
        tools.list_windows()
    assert "agent not reachable" in str(ei.value) and "gate" in str(ei.value)


def test_unreachable_agent_is_restarted_through_the_host(monkeypatch):
    g = FakeGate({"status": "status: running\nwinbench-agent: down", "agent-start": ""})
    monkeypatch.setattr(tools, "get_gate", lambda: g)
    monkeypatch.setattr(tools, "get_tunnel", lambda: FakeTunnel())
    monkeypatch.setattr(tools, "get_client", lambda: FailingClient(AgentUnreachable("RemoteDisconnected")))
    monkeypatch.setattr(tools, "_wait_agent", lambda timeout=120: "agent up after 9s")
    with pytest.raises(ToolError) as ei:
        tools.run("whoami")
    assert ("agent-start", ()) in g.calls
    msg = str(ei.value)
    assert "agent up after 9s" in msg and "repeat" in msg.lower()


def test_tool_agent_error_text(monkeypatch):
    err = AgentError("element e9 is stale; call screen_describe again", type="StaleElement")
    monkeypatch.setattr(tools, "get_client", lambda: FailingClient(err))
    with pytest.raises(ToolError, match=r"error \(StaleElement\): element e9 is stale; call screen_describe again"):
        tools.ui_click("e9")


def test_unexpected_exception_is_reported_with_its_text(monkeypatch):
    monkeypatch.setattr(tools, "get_client", lambda: FailingClient(KeyError("png_b64")))
    with pytest.raises(ToolError, match="KeyError.*png_b64"):
        tools.list_windows()


def test_get_client_probes_health_after_a_fresh_tunnel(monkeypatch):
    class T(FakeTunnel):
        fresh = True

    class C:
        def __init__(self, *a, **k):
            pass

        def health(self):
            raise AgentUnreachable("timed out")

    monkeypatch.setattr(tools, "get_tunnel", lambda: T())
    monkeypatch.setattr(tools, "AgentClient", C)
    monkeypatch.setattr(tools, "load_token", lambda: "t")
    with pytest.raises(AgentUnreachable, match="health probe"):
        tools.get_client()


def test_get_client_skips_the_probe_on_an_established_tunnel(monkeypatch):
    class C:
        def __init__(self, *a, **k):
            pass

        def health(self):
            raise AssertionError("must not probe")

    monkeypatch.setattr(tools, "get_tunnel", lambda: FakeTunnel())
    monkeypatch.setattr(tools, "AgentClient", C)
    monkeypatch.setattr(tools, "load_token", lambda: "t")
    monkeypatch.setattr(tools, "_suspect", False)
    assert isinstance(tools.get_client(), C)


def test_vm_status_adds_a_winbench_agent_probe(monkeypatch):
    monkeypatch.setattr(tools, "get_gate", lambda: FakeGate({"status": "status: running\nqemu-agent: ok"}))
    monkeypatch.setattr(tools, "_probe_agent", lambda: "ok (pid 6196, up 61 s)")
    out = tools.vm_status()
    assert "status: running" in out and "winbench-agent: ok (pid 6196" in out


def test_probe_agent_reports_down_without_raising(monkeypatch):
    class C:
        def __init__(self, *a, **k):
            pass

        def health(self):
            raise AgentUnreachable("timed out")

    monkeypatch.setattr(tools, "get_tunnel", lambda: FakeTunnel())
    monkeypatch.setattr(tools, "AgentClient", C)
    monkeypatch.setattr(tools, "load_token", lambda: "t")
    assert tools._probe_agent().startswith("down")


def test_instructions_warn_about_killing_the_agent_and_repeating_failures():
    text = tools.INSTRUCTIONS
    assert "agent_restart" in text and "taskkill" in text and "absolute" in text


def test_fmt_run_timeout():
    s = tools.fmt_run({"exit": None, "stdout": "partial", "stderr": "", "timed_out": True, "duration_s": 60.0, "truncated": False})
    assert "timed out" in s and "partial" in s


def test_fmt_run_normal():
    s = tools.fmt_run({"exit": 3, "stdout": "out\n", "stderr": "err\n", "timed_out": False, "duration_s": 0.4, "truncated": True})
    assert s.startswith("exit=3") and "--- stdout" in s and "--- stderr" in s and "truncated" in s


def test_fmt_windows():
    rows = [{"hwnd": 65792, "title": "Untitled - Notepad", "pid": 4242, "rect": [10, 20, 810, 620], "minimized": False}]
    assert tools.fmt_windows(rows) == "0x10100 Untitled - Notepad [4242] (10,20) 800x600"


def test_screenshot_saves_png(monkeypatch, tmp_path):
    png = base64.b64encode(b"\x89PNG\r\n\x1a\nfake").decode()
    monkeypatch.setattr(tools, "get_client", lambda: FakeClient({"screenshot": {"png_b64": png, "width": 1280, "height": 800}}))
    out = tools.screenshot(save_as=str(tmp_path / "a.png"))
    assert isinstance(out, str) and out.startswith("saved ") and "1280x800" in out
    assert (tmp_path / "a.png").read_bytes().startswith(b"\x89PNG")


def test_screenshot_include_image_returns_image_block(monkeypatch, tmp_path):
    png = base64.b64encode(b"\x89PNG\r\n\x1a\nfake").decode()
    monkeypatch.setattr(tools, "get_client", lambda: FakeClient({"screenshot": {"png_b64": png, "width": 1280, "height": 800}}))
    out = tools.screenshot(save_as=str(tmp_path / "b.png"), include_image=True)
    assert isinstance(out, list) and len(out) == 2 and out[1].type == "image"


def test_vm_screenshot_host_saves(monkeypatch, tmp_path):
    monkeypatch.setattr(tools, "get_gate", lambda: FakeGate())
    out = tools.vm_screenshot_host(save_as=str(tmp_path / "h.png"))
    assert out.startswith("saved ") and (tmp_path / "h.png").read_bytes().startswith(b"\x89PNG")


def test_run_passes_params(monkeypatch):
    c = FakeClient({"run": {"exit": 0, "stdout": "admin\n", "stderr": "", "timed_out": False, "duration_s": 0.1, "truncated": False}})
    monkeypatch.setattr(tools, "get_client", lambda: c)
    assert "admin" in tools.run("whoami", timeout=5, shell="powershell")
    assert c.calls == [("run", {"cmd": "whoami", "cwd": None, "timeout": 5, "shell": "powershell"})]


class RecordingClient(FakeClient):
    def __init__(self, results):
        super().__init__(results)
        self.raw = []

    def rpc(self, method, **params):
        self.raw.append((method, dict(params)))
        return super().rpc(method, **params)


def test_wait_for_and_dbg_open_client_timeouts_exceed_agent_timeouts(monkeypatch):
    c = RecordingClient({"wait_for": {"found": True, "elapsed_s": 1, "match": "x"}, "dbg_open": {"session": "s1", "pid": 5, "output": "0:000>"}})
    monkeypatch.setattr(tools, "get_client", lambda: c)
    tools.wait_for(window="x", timeout=200)
    tools.dbg_open("5")
    w = c.raw[0][1]
    d = c.raw[1][1]
    assert w["_client_timeout"] > 200 + 30
    assert d["_client_timeout"] > d["timeout"]


def test_type_text_sets_worker_timeout_from_length(monkeypatch):
    c = RecordingClient({"type_text": {"typed": 3000}})
    monkeypatch.setattr(tools, "get_client", lambda: c)
    tools.type_text("x" * 3000, delay_ms=50)
    p = c.raw[0][1]
    assert p["_timeout"] >= 150 + 30 and p["_client_timeout"] > p["_timeout"]


def test_unreachable_stops_tunnel_so_next_call_restarts_it(monkeypatch):
    class T:
        stopped = False

        def stop(self):
            self.stopped = True

    t = T()
    monkeypatch.setattr(tools, "get_tunnel", lambda: t)
    monkeypatch.setattr(tools, "get_client", lambda: FailingClient(AgentUnreachable("timeout")))
    monkeypatch.setattr(tools, "get_gate", lambda: FakeGate({"status": "status: running", "agent-start": GateError("no")}))
    with pytest.raises(ToolError):
        tools.list_windows()
    assert t.stopped is True


def test_vm_tools_cover_start_and_guarded_delsnapshot(monkeypatch):
    g = FakeGate({"status": "status: stopped\nagent: down", "start": "", "delsnapshot": ""})
    monkeypatch.setattr(tools, "get_gate", lambda: g)
    monkeypatch.setattr(tools, "_wait_agent", lambda timeout=120: "agent up after 1s")
    assert "start" in tools.vm_start()
    assert "refus" in tools.vm_delsnapshot("clean").lower()
    assert "refus" in tools.vm_delsnapshot("pre-winbench").lower()
    assert "deleted" in tools.vm_delsnapshot("tmp1")
    tools.vm_reset()
    assert ("start", ()) in g.calls  # a stopped VM is started instead of reset


def test_kill_and_dbg_open_accept_int_pids():
    import inspect

    assert "int" in str(inspect.signature(tools.kill).parameters["target"].annotation)
    assert "int" in str(inspect.signature(tools.dbg_open).parameters["target"].annotation)


def test_all_spec_tools_registered():
    names = {t.name for t in asyncio.run(tools.mcp.list_tools())}
    expected = {
        "screen_describe", "screen_ocr", "screenshot", "list_windows", "wait_for",
        "ui_click", "ui_invoke", "ui_set_value", "focus_window", "close_window", "mouse", "keys", "type_text",
        "upload", "download", "ls", "read_text", "write_text", "delete",
        "run", "start", "processes", "kill", "modules",
        "crashes", "analyze_dump", "event_log", "dbg_open", "dbg_cmd", "dbg_close",
        "vm_status", "vm_snapshot", "vm_snapshots", "vm_rollback", "vm_reset", "vm_screenshot_host", "vm_keys_host",
        "ui_scroll", "move_window", "vm_lock", "vm_unlock", "vm_lock_status",
    }
    missing = expected - names
    assert not missing, missing


def test_fmt_windows_marks_windows_of_a_debugger_stopped_process():
    s = tools.fmt_windows([
        {"hwnd": 0x70058, "title": "Sample App", "pid": 2592, "rect": [0, 0, 640, 480], "minimized": False, "stopped": "s32"},
        {"hwnd": 0x100ee, "title": "Program Manager", "pid": 5352, "rect": [0, 0, 1280, 800], "minimized": False, "stopped": None},
    ])
    first, second = s.splitlines()
    assert first.endswith("[stopped in debugger s32: UI calls refused until dbg_cmd(s32, 'g') or dbg_close]")
    assert "[stopped" not in second


def test_desktop_timeout_from_the_agent_points_at_debugger_sessions(monkeypatch):
    monkeypatch.setattr(tools, "get_client", lambda: FailingClient(AgentError("desktop operation timed out after 120.0s", type="TimeoutError")))
    with pytest.raises(ToolError, match="timed out.*dbg_sessions"):
        tools.screen_describe()


def test_instructions_explain_debugger_stopped_windows():
    text = tools.INSTRUCTIONS
    assert "stopped" in text and "dbg_cmd" in text and "'g'" in text


def _fake_screenshot(monkeypatch):
    png = base64.b64encode(b"\x89PNG\r\n\x1a\nfake").decode()
    monkeypatch.setattr(tools, "get_client", lambda: FakeClient({"screenshot": {"png_b64": png, "width": 1280, "height": 800}}))


def test_screenshot_returns_the_image_by_default_in_image_mode(monkeypatch, tmp_path):
    _fake_screenshot(monkeypatch)
    monkeypatch.setattr(tools.config, "IMAGES", True)
    out = tools.screenshot(save_as=str(tmp_path / "c.png"))
    assert isinstance(out, list) and out[1].type == "image" and out[1].mime_type == "image/png"


def test_screenshot_stays_text_only_without_image_mode(monkeypatch, tmp_path):
    _fake_screenshot(monkeypatch)
    monkeypatch.setattr(tools.config, "IMAGES", False)
    assert isinstance(tools.screenshot(save_as=str(tmp_path / "d.png")), str)


def test_screenshot_include_image_false_overrides_image_mode(monkeypatch, tmp_path):
    _fake_screenshot(monkeypatch)
    monkeypatch.setattr(tools.config, "IMAGES", True)
    assert isinstance(tools.screenshot(save_as=str(tmp_path / "e.png"), include_image=False), str)


def test_vm_screenshot_host_returns_the_image_in_image_mode(monkeypatch, tmp_path):
    monkeypatch.setattr(tools, "get_gate", lambda: FakeGate())
    monkeypatch.setattr(tools.config, "IMAGES", True)
    out = tools.vm_screenshot_host(save_as=str(tmp_path / "h2.png"))
    assert isinstance(out, list) and out[0].text.startswith("saved ") and out[1].type == "image"
    assert base64.b64decode(out[1].data).startswith(b"\x89PNG")


def test_instructions_mention_screenshots_only_in_image_mode():
    assert "screenshot" in tools.build_instructions(images=True)
    assert "screenshot" not in tools.build_instructions(images=False)
    assert tools.build_instructions(images=False) == tools.build_instructions(False)


def test_image_mode_comes_from_the_environment(monkeypatch):
    from winbench import config

    monkeypatch.setenv("WINBENCH_IMAGES", "1")
    assert config.images_enabled() is True
    monkeypatch.setenv("WINBENCH_IMAGES", "0")
    assert config.images_enabled() is False
    monkeypatch.delenv("WINBENCH_IMAGES")
    assert config.images_enabled() is False

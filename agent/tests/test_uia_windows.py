"""list_windows and the debugger-stopped guard, with the Win32 and UIA layers faked (runs on any OS)."""

import pytest

from winbench_agent import debug, uia
from winbench_agent.elements import Node

ROWS = [
    {"hwnd": 0x70058, "title": "Sample App", "class": "SampleAppClass", "pid": 2592, "rect": [0, 0, 640, 480], "minimized": False},
    {"hwnd": 0x100ee, "title": "Program Manager", "class": "Progman", "pid": 5352, "rect": [0, 0, 1280, 800], "minimized": False},
]


@pytest.fixture
def frozen(monkeypatch):
    monkeypatch.setattr(uia, "_enum_top_windows", lambda: [dict(r) for r in ROWS])
    monkeypatch.setattr(uia, "_window_pid", lambda hwnd: 2592 if hwnd == 0x70058 else 5352)
    monkeypatch.setattr(debug, "stopped_pids", lambda: {2592: "s32"})
    monkeypatch.setattr(uia, "DESKTOP", None)  # any UIA use would blow up: list_windows must not need it

    class U32:  # the window exists and is shown; only the debugger check should decide
        IsWindow = staticmethod(lambda h: 1)
        IsWindowVisible = staticmethod(lambda h: 1)
        IsIconic = staticmethod(lambda h: 0)

    monkeypatch.setattr(uia, "_user32", lambda: U32)


def test_list_windows_comes_from_win32_and_marks_debugger_stopped_processes(frozen):
    wins = uia.list_windows()
    by_pid = {w["pid"]: w for w in wins}
    assert by_pid[2592]["stopped"] == "s32"
    assert by_pid[5352]["stopped"] is None
    assert by_pid[2592]["visible"] is True and by_pid[2592]["title"] == "Sample App"


def test_window_line_shows_the_stopped_marker(frozen):
    lines = [uia.fmt_window_line(w) for w in uia.list_windows()]
    assert lines[0].endswith("[stopped in debugger s32: UI calls refused until dbg_cmd(s32, 'g') or dbg_close]")
    assert "[stopped" not in lines[1]


def test_wrap_handle_refuses_a_window_of_a_stopped_debuggee(frozen):
    with pytest.raises(uia.StoppedInDebugger, match="pid 2592.*session s32.*dbg_cmd"):
        uia._wrap_handle(0x70058)


def test_stale_reason_reports_a_stopped_debuggee_before_touching_uia(frozen):
    node = Node(id="e1", depth=0, ctype="Button", name="OK", auto_id="", rect=(0, 0, 10, 10), value=None, focused=False, enabled=True, ref=None)
    node.top_hwnd = 0x70058  # type: ignore[attr-defined]
    assert uia._stale_reason(node) == "process 2592 is stopped in debugger session s32"

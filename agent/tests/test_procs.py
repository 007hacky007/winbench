import os
import sys
import time

import pytest

from winbench_agent.procs import build_cmdline, decode_output, kill, processes, run, start

PY = f'"{sys.executable}"'


def test_run_captures_output_and_exit():
    r = run(f"{PY} -c \"import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)\"")
    assert (r["exit"], r["stdout"].strip(), r["stderr"].strip(), r["timed_out"]) == (3, "out", "err", False)
    assert r["truncated"] is False and r["duration_s"] >= 0


def test_run_cwd(tmp_path):
    r = run(f"{PY} -c \"import os; print(os.getcwd())\"", cwd=str(tmp_path))
    assert r["stdout"].strip() == str(tmp_path.resolve())


def test_run_timeout_kills_process():
    r = run(f"{PY} -c \"import time,sys; print('partial', flush=True); time.sleep(30)\"", timeout=1)
    assert r["timed_out"] is True
    assert "partial" in r["stdout"]
    assert r["duration_s"] < 5


def test_run_truncates_tail():
    r = run(f"{PY} -c \"print('x'*100000)\"", max_output=1000)
    assert r["truncated"] is True
    assert len(r["stdout"]) <= 1100
    assert r["stdout"].endswith("x\n") or r["stdout"].endswith("x")


def test_start_and_kill():
    pid = start(sys.executable, '-c "import time; time.sleep(60)"')["pid"]
    assert any(p["pid"] == pid for p in processes())
    assert kill(pid)["killed"] == [pid]
    assert not any(p["pid"] == pid for p in processes())


def test_processes_filter_matches_name():
    pid = start(sys.executable, '-c "import time; time.sleep(60)"')["pid"]
    try:
        names = {p["name"].lower() for p in processes("python")}
        assert any("python" in n for n in names)
        assert processes("definitely-not-a-process-name") == []
    finally:
        kill(pid)


def test_kill_by_name_case_insensitive():
    assert kill("definitely-not-running.exe")["killed"] == []


def test_run_returns_promptly_when_a_background_child_keeps_pipes_open():
    # the shell exits at once but the orphaned sleep still holds the pipes: no timeout, no hang
    t0 = time.monotonic()
    r = run("sleep 15 & echo started", timeout=10)
    assert r["timed_out"] is False and r["exit"] == 0 and "started" in r["stdout"]
    assert time.monotonic() - t0 < 5


def test_run_timeout_returns_even_if_orphaned_grandchild_keeps_pipes_open():
    # (sleep 15 &) is reparented away from the shell, so the kill-tree cannot reach it; run() must still return
    t0 = time.monotonic()
    r = run("(sleep 15 &); echo started; sleep 30", timeout=1)
    assert r["timed_out"] is True and "started" in r["stdout"]
    assert time.monotonic() - t0 < 8


def test_build_cmdline_keeps_quoted_args_intact():
    assert build_cmdline("app.exe", '-f "C:\\bench\\my file.txt"') == 'app.exe -f "C:\\bench\\my file.txt"'
    assert build_cmdline("C:\\Program Files\\x\\app.exe", "") == '"C:\\Program Files\\x\\app.exe"'
    assert build_cmdline("app.exe", "a b") == "app.exe a b"


def test_kill_refuses_own_process():
    with pytest.raises(PermissionError):
        kill(os.getpid())
    with pytest.raises(PermissionError):
        kill(os.path.basename(sys.executable))


def test_defender_state_from_process_names():
    from winbench_agent.procs import defender_state

    assert defender_state(["explorer.exe", "MsMpEng.exe"]) == "running"
    assert defender_state(["explorer.exe", "msmpeng.exe"]) == "running"
    assert defender_state(["explorer.exe", "pythonw.exe"]) == "off"
    assert defender_state([]) == "off"


def test_decode_output_utf8_and_utf16():
    assert decode_output("héllo\n".encode("utf-8")) == "héllo\n"
    assert decode_output(b"\xff\xfe" + "ProcDump v12\r\n".encode("utf-16-le")) == "ProcDump v12\r\n"
    # Sysinternals tools emit UTF-16LE without a BOM when redirected
    assert decode_output("ProcDump v12.02 - Sysinternals\r\n".encode("utf-16-le")) == "ProcDump v12.02 - Sysinternals\r\n"
    assert decode_output(b"") == ""
    assert "�" in decode_output(b"\xff\xfe\xfa")  # invalid bytes never raise


def test_run_refuses_commands_that_kill_the_agent_itself():
    me = os.getpid()
    for cmd, shell in [
        (f"taskkill /F /PID {me}", "cmd"),
        ("taskkill /IM pythonw.exe /F", "cmd"),
        (f"Stop-Process -Id {me} -Force", "powershell"),
        ("Stop-Process -Name pythonw", "powershell"),
        ("wmic process where name='pythonw.exe' delete", "cmd"),
    ]:
        with pytest.raises(PermissionError, match="agent_restart"):
            run(cmd, shell=shell)
    # other pids and names are untouched
    assert run(f"echo taskkill /PID {me + 1}")["exit"] == 0


def test_agent_respawn_argv_goes_through_the_scheduled_task():
    from winbench_agent.procs import agent_respawn_argv

    argv = agent_respawn_argv("C:\\py\\pythonw.exe")
    assert argv[0] == "C:\\py\\pythonw.exe"
    joined = " ".join(argv)
    assert "schtasks" in joined and "winbench-agent" in joined

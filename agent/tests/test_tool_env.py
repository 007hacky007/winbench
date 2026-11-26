import os

from winbench_agent.procs import tool_env


def test_tool_env_prepends_existing_dirs_only(tmp_path):
    a = tmp_path / "a"
    a.mkdir()
    env = tool_env({"PATH": "/usr/bin", "X": "1"}, [str(a), str(tmp_path / "missing")])
    assert env["PATH"].split(os.pathsep)[:1] == [str(a)]
    assert "missing" not in env["PATH"]
    assert env["PATH"].endswith("/usr/bin") and env["X"] == "1"


def test_tool_env_sets_symbol_path_without_overriding():
    env = tool_env({"PATH": ""}, [])
    assert env["_NT_SYMBOL_PATH"].startswith("srv*")
    env2 = tool_env({"PATH": "", "_NT_SYMBOL_PATH": "custom"}, [])
    assert env2["_NT_SYMBOL_PATH"] == "custom"

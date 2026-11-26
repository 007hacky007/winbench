from pathlib import Path

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from winbench import tools


@pytest.mark.parametrize("p", ["~/.ssh/id_ed25519", "~/.SSH/id_ed25519", "~/.config/winbench/token", "~/.aws/credentials",
                               "~/.zsh_history", "~/Library/Application Support/x.db", "~/library/keychains/login.keychain-db"])
def test_upload_refuses_secrets(p):
    with pytest.raises(ToolError):
        tools._readable_for_upload(p)


def test_upload_allows_project_file(tmp_path):
    f = tmp_path / "app.exe"
    assert tools._readable_for_upload(str(f)) == str(f.resolve())


@pytest.mark.parametrize("p", ["~/.zshrc", "~/.ZSHRC", "~/LIBRARY/LaunchAgents/y.plist", "~/src/repo/.vscode/tasks.json", "~/.ssh/authorized_keys", "~/Library/LaunchAgents/x.plist", "~/src/repo/.git/hooks/pre-commit"])
def test_vm_writes_refuse_sensitive(p):
    with pytest.raises(ToolError):
        tools._writable_from_vm(p)


def test_vm_writes_allow_dumps():
    assert tools._writable_from_vm(str(tools.DUMPS_DIR / "a.dmp")) == (tools.DUMPS_DIR / "a.dmp").resolve()
    assert tools._writable_from_vm("~/winbench/shots/x.png") == Path("~/winbench/shots/x.png").expanduser().resolve()


def test_vm_writes_refuse_overwrite(tmp_path):
    f = tmp_path / "Makefile"
    f.write_text("x")
    with pytest.raises(ToolError):
        tools._writable_from_vm(str(f))
    assert tools._writable_from_vm(str(tmp_path / "new.log")) == (tmp_path / "new.log").resolve()


def test_upload_allows_nested_build_dir(tmp_path):
    f = tmp_path / ".build" / "app.exe"
    assert tools._readable_for_upload(str(f)) == str(f.resolve())


def test_vm_writes_refuse_repo_and_winbench_root():
    with pytest.raises(ToolError):
        tools._writable_from_vm(str(tools.config.REPO / "server" / "winbench" / "new.py"))
    f = tools.DUMPS_DIR.parent / "tunnel.log"
    if f.exists():
        with pytest.raises(ToolError):
            tools._writable_from_vm(str(f))

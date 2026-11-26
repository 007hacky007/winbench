from pathlib import Path

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from winbench import tools


@pytest.mark.parametrize("p", ["~/.ssh/id_ed25519", "~/.config/winbench/token", "~/.aws/credentials"])
def test_upload_refuses_secrets(p):
    with pytest.raises(ToolError):
        tools._readable_for_upload(p)


def test_upload_allows_project_file(tmp_path):
    f = tmp_path / "app.exe"
    assert tools._readable_for_upload(str(f)) == str(f.resolve())


@pytest.mark.parametrize("p", ["~/.zshrc", "~/.ssh/authorized_keys", "~/Library/LaunchAgents/x.plist", "~/src/repo/.git/hooks/pre-commit"])
def test_vm_writes_refuse_sensitive(p):
    with pytest.raises(ToolError):
        tools._writable_from_vm(p)


def test_vm_writes_allow_dumps():
    assert tools._writable_from_vm(str(tools.DUMPS_DIR / "a.dmp")) == (tools.DUMPS_DIR / "a.dmp").resolve()
    assert tools._writable_from_vm("~/winbench/shots/x.png") == Path("~/winbench/shots/x.png").expanduser().resolve()

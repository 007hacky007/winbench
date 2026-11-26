import pytest

import winbench_gate as g


@pytest.fixture(autouse=True)
def gate_conf(tmp_path, monkeypatch):
    conf = tmp_path / "winbench-gate.conf"
    conf.write_text("WINBENCH_VMID=100\nWINBENCH_VM_IP=192.0.2.7\nWINBENCH_AGENT_PORT=8765\n")
    monkeypatch.setattr(g, "CONF_PATH", str(conf))
    g.load_conf()
    return conf

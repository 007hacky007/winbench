"""Lease client against the real host state machine (winbench_gate.lease_apply) behind a fake gate."""

import asyncio
import json
import shlex

import pytest
from mcp.server.mcpserver.exceptions import ToolError

import winbench_gate
from winbench import lease as L
from winbench import tools
from winbench.gate import GateError


class Host:
    """The host gate: one shared state, a settable clock."""

    def __init__(self):
        self.state = winbench_gate.lease_empty()
        self.now = 1000.0
        self.calls = []

    def gate(self):
        host = self

        class G:
            def run(self, op, *args, timeout=90):
                cmd = " ".join(shlex.quote(a) for a in (op, *args))
                winbench_gate.parse_command(cmd)  # what the forced command would accept
                host.calls.append(args)
                return json.dumps(winbench_gate.lease_apply(host.state, args[0], list(args[1:]), host.now)) + "\n"

        return G()


@pytest.fixture
def host(monkeypatch):
    monkeypatch.setattr(L, "BEAT_S", 3600)  # no background beats during tests
    return Host()


def test_first_session_takes_a_free_vm(host):
    a = L.Lease(host.gate, label="proj-a")
    a.ensure()
    assert a.role == "holder"


def test_second_session_is_queued_with_an_explanation(host):
    a, b = L.Lease(host.gate, label="proj-a"), L.Lease(host.gate, label="proj-b")
    a.ensure()
    with pytest.raises(L.LeaseBusy, match=r"(?s)in use by another session.*held by proj-a.*#1 in the queue"):
        b.ensure()
    assert b.role == "queued"
    a.release()
    b.ensure()
    assert b.role == "holder"


def test_cached_holder_skips_the_host_until_stale(host, monkeypatch):
    a = L.Lease(host.gate, label="a")
    a.ensure()
    n = len(host.calls)
    a.ensure()
    assert len(host.calls) == n
    a.checked -= L.FRESH_S + 1
    a.ensure()
    assert host.calls[-1][0] == "beat" and host.calls[-1][2] == "1"


def test_lost_lease_says_why(host):
    a, b = L.Lease(host.gate, label="a"), L.Lease(host.gate, label="b")
    a.ensure()
    b.wait(0, steal=True)
    a.checked = 0
    with pytest.raises(L.LeaseBusy, match=r"(?s)lease was lost.*taken over by b"):
        a.ensure()


def test_wait_polls_until_granted(host, monkeypatch):
    a, b = L.Lease(host.gate, label="a"), L.Lease(host.gate, label="b")
    a.ensure()
    polls = []

    def fake_sleep(s):
        polls.append(s)
        if len(polls) == 2:
            a.release()

    monkeypatch.setattr(L.time, "sleep", fake_sleep)
    view = b.wait(60, poll_s=0.01)
    assert view["you"] == "holder" and len(polls) == 2


def test_disabled_lease_never_calls_the_host():
    lease = L.Lease(lambda: (_ for _ in ()).throw(AssertionError("gate used")), enabled=False)
    lease.ensure()


def test_outdated_host_gate_gives_install_hint():
    class Old:
        def run(self, *a, **k):
            raise GateError("gate lease failed (exit 2): winbench-gate: unknown op 'lease'\nusage: ...")

    with pytest.raises(L.LeaseUnavailable, match="install-host.sh"):
        L.Lease(lambda: Old()).ensure()


def test_labels_are_sanitized_for_the_gate():
    assert L.sanitize_label("fix crash; rm -rf /") == "fix_crash_rm_-rf"
    assert L.sanitize_label("") == "session"
    assert len(L.sanitize_label("x" * 100)) == 60


def test_vm_tools_are_refused_while_another_session_holds_the_vm(host, monkeypatch):
    other = L.Lease(host.gate, label="other-proj")
    other.ensure()
    monkeypatch.setattr(tools, "_lease", L.Lease(host.gate, label="me"))
    monkeypatch.setattr(tools, "get_client", lambda: (_ for _ in ()).throw(AssertionError("agent called")))
    with pytest.raises(ToolError, match="held by other-proj"):
        tools.list_windows()
    assert "held by other-proj" in tools.vm_lock_status()  # lease tools work without the lease


def test_holder_is_told_when_others_wait(host, monkeypatch):
    me = L.Lease(host.gate, label="me")
    monkeypatch.setattr(tools, "_lease", me)

    class C:
        def rpc(self, method, **p):
            return []

    monkeypatch.setattr(tools, "get_client", lambda: C())
    assert "waiting" not in tools.list_windows()
    with pytest.raises(L.LeaseBusy):
        L.Lease(host.gate, label="other").ensure()
    me.checked = 0  # next call refreshes the view from the host
    assert "1 other session(s) waiting" in tools.list_windows()


def test_vm_lock_and_unlock_tools(host, monkeypatch):
    me = L.Lease(host.gate, label="me")
    monkeypatch.setattr(tools, "_lease", me)
    out = tools.vm_lock(wait_s=0, idle_minutes=60, purpose="testing app")
    assert out.startswith("VM locked") and "after 60 min" in out
    assert host.state["holder"]["label"].startswith("testing_app@")
    assert tools.vm_unlock().startswith("released")
    assert host.state["holder"] is None


def test_lease_tools_are_registered():
    names = {t.name for t in asyncio.run(tools.mcp.list_tools())}
    assert {"vm_lock", "vm_unlock", "vm_lock_status"} <= names


def _idle_out(host, holder, waiter, seconds):
    t = host.now
    while host.now < t + seconds:
        host.now += 30
        waiter.beat()
        holder._call("beat", holder.sid, "0")


def test_regained_lease_warns_that_another_session_used_the_vm(host):
    a, b = L.Lease(host.gate, label="proj-a"), L.Lease(host.gate, label="proj-b")
    a.idle_s = 300
    assert a.ensure() == ""
    with pytest.raises(L.LeaseBusy):
        b.ensure()
    _idle_out(host, a, b, 330)  # a idles out, b is promoted
    b.release()
    a.checked = 0
    note = a.ensure()
    assert "WARNING" in note and "proj-b used the VM" in note and "idle limit 5 min" in note
    assert a.ensure() == ""  # said once


def test_regained_lease_without_others_is_a_quiet_note(host):
    a = L.Lease(host.gate, label="a")
    a.idle_s = 300
    a.ensure()
    host.now += 400
    a.checked = 0
    note = a.ensure()
    assert "no other session used the VM" in note and "WARNING" not in note


def test_unlock_then_relock_by_nobody_else_says_nothing(host):
    a = L.Lease(host.gate, label="a")
    a.ensure()
    a.release()
    assert a.ensure() == ""


def test_tool_result_carries_the_regain_warning(host, monkeypatch):
    a, b = L.Lease(host.gate, label="proj-a"), L.Lease(host.gate, label="proj-b")
    monkeypatch.setattr(tools, "_lease", a)

    class C:
        def rpc(self, method, **p):
            return []

    monkeypatch.setattr(tools, "get_client", lambda: C())
    tools.list_windows()
    b.wait(0, steal=True)
    b.release()
    a.checked = 0
    out = tools.list_windows()
    assert "taken over by proj-b" in out and "proj-b used the VM since" in out


def test_vm_lock_reports_the_regain_warning(host, monkeypatch):
    a, b = L.Lease(host.gate, label="proj-a"), L.Lease(host.gate, label="proj-b")
    monkeypatch.setattr(tools, "_lease", a)
    tools.vm_lock(wait_s=0)
    b.wait(0, steal=True)
    b.release()
    a.beat()  # learns that it lost the lease
    assert "proj-b used the VM since" in tools.vm_lock(wait_s=0)


def test_instructions_tell_the_model_to_raise_the_idle_limit_before_long_work():
    assert "BEFORE anything long" in tools.INSTRUCTIONS and "idle_minutes" in tools.INSTRUCTIONS

import json

import pytest

import winbench_gate as g


def run(state, action, *args, now):
    return g.lease_apply(state, action, list(args), now)


def test_first_session_gets_the_lease_at_once():
    st = g.lease_empty()
    v = run(st, "acquire", "a", "900", "proj-a", now=0)
    assert v["you"] == "holder" and v["holder"]["label"] == "proj-a" and v["queue"] == []


def test_second_session_queues_and_is_promoted_on_release():
    st = g.lease_empty()
    run(st, "acquire", "a", "900", "proj-a", now=0)
    v = run(st, "acquire", "b", "900", "proj-b", now=1)
    assert v["you"] == "queued" and v["position"] == 1 and v["holder"]["sid"] == "a"
    run(st, "acquire", "c", "900", "proj-c", now=2)
    run(st, "release", "a", now=3)
    assert run(st, "status", now=3)["holder"]["sid"] == "b"
    assert run(st, "beat", "c", "0", now=4)["position"] == 1


def test_release_reports_why_to_the_former_holder():
    st = g.lease_empty()
    run(st, "acquire", "a", "900", "x", now=0)
    run(st, "release", "a", now=5)
    v = run(st, "beat", "a", "1", now=6)
    assert v["you"] == "none" and v["ended"]["reason"] == "released"


def test_dead_holder_expires_after_missing_heartbeats():
    st = g.lease_empty()
    run(st, "acquire", "a", "900", "x", now=0)
    run(st, "acquire", "b", "900", "y", now=0)
    for t in range(30, 300, 30):
        run(st, "beat", "b", "0", now=t)  # b stays alive, a went silent
    v = run(st, "status", now=300)
    assert v["holder"]["sid"] == "b"
    assert "no heartbeat" in run(st, "beat", "a", "1", now=301)["ended"]["reason"]


def test_idle_holder_expires_even_while_heartbeating():
    st = g.lease_empty()
    run(st, "acquire", "a", "300", "x", now=0)
    run(st, "acquire", "b", "900", "y", now=0)
    t = 0
    while t < 330:
        t += 30
        run(st, "beat", "a", "0", now=t)  # alive but not using the VM
        run(st, "beat", "b", "0", now=t)
    v = run(st, "beat", "a", "0", now=t)
    assert v["you"] == "none" and "idle limit 5 min" in v["ended"]["reason"]
    assert v["holder"]["sid"] == "b"


def test_use_keeps_the_lease():
    st = g.lease_empty()
    run(st, "acquire", "a", "300", "x", now=0)
    for t in range(30, 1000, 30):
        assert run(st, "beat", "a", "1", now=t)["you"] == "holder"


def test_dead_queue_entries_are_skipped():
    st = g.lease_empty()
    run(st, "acquire", "a", "900", "x", now=0)
    run(st, "acquire", "b", "900", "y", now=0)  # b never beats again
    run(st, "acquire", "c", "900", "z", now=0)
    for t in range(30, 240, 30):
        run(st, "beat", "a", "1", now=t)
        run(st, "beat", "c", "0", now=t)
    run(st, "release", "a", now=240)
    assert run(st, "status", now=240)["holder"]["sid"] == "c"


def test_steal_takes_over_and_tells_the_old_holder():
    st = g.lease_empty()
    run(st, "acquire", "a", "900", "x", now=0)
    run(st, "acquire", "b", "900", "y", now=1)
    v = run(st, "steal", "b", "900", "y", now=2)
    assert v["you"] == "holder" and v["queue"] == []
    assert "taken over by y" in run(st, "beat", "a", "1", now=3)["ended"]["reason"]


def test_queued_session_can_leave():
    st = g.lease_empty()
    run(st, "acquire", "a", "900", "x", now=0)
    run(st, "acquire", "b", "900", "y", now=0)
    v = run(st, "release", "b", now=1)
    assert v["you"] == "none" and v["queue"] == []


def test_op_lease_persists_state(tmp_path, capsys):
    assert g.op_lease(["acquire", "a", "900", "x"], lease_dir=str(tmp_path)) == 0
    assert json.loads(capsys.readouterr().out)["you"] == "holder"
    g.op_lease(["acquire", "b", "900", "y"], lease_dir=str(tmp_path))
    assert json.loads(capsys.readouterr().out)["position"] == 1
    g.op_lease(["status"], lease_dir=str(tmp_path))
    assert json.loads(capsys.readouterr().out)["holder"]["sid"] == "a"


@pytest.mark.parametrize(
    "cmd",
    [
        "lease status",
        "lease acquire ab12 900 my-proj",
        "lease steal ab12 60 my-proj",
        "lease beat ab12 1",
        "lease release ab12",
    ],
)
def test_parse_lease_ok(cmd):
    assert g.parse_command(cmd)[0] == "lease"


@pytest.mark.parametrize(
    "cmd",
    [
        "lease",
        "lease grab ab",
        "lease acquire ab 900",
        "lease acquire ab 5 x",
        "lease acquire ab 999999 x",
        "lease acquire 'a b' 900 x",
        "lease acquire ab 900 'x;id'",
        "lease beat ab 2",
        "lease release ../x",
        "lease status extra",
    ],
)
def test_parse_lease_rejects(cmd):
    with pytest.raises(ValueError):
        g.parse_command(cmd)


def test_regrant_names_the_sessions_that_used_the_vm_in_between():
    st = g.lease_empty()
    assert run(st, "acquire", "a", "300", "proj-a", now=0)["others_since"] == []
    run(st, "acquire", "b", "900", "proj-b", now=0)
    t = 0
    while t < 330:  # a idles out, b takes over
        t += 30
        run(st, "beat", "a", "0", now=t)
        run(st, "beat", "b", "0", now=t)
    run(st, "release", "b", now=t)
    v = run(st, "acquire", "a", "300", "proj-a", now=t + 1)
    assert v["you"] == "holder" and v["held_before"] and v["others_since"] == ["proj-b"]


def test_regrant_without_anyone_in_between_reports_nobody():
    st = g.lease_empty()
    run(st, "acquire", "a", "900", "x", now=0)
    run(st, "release", "a", now=1)
    v = run(st, "acquire", "a", "900", "x", now=2)
    assert v["held_before"] and v["others_since"] == [] and v["grant"] == 2


def test_old_state_files_without_grant_fields_still_work():
    st = {"holder": None, "queue": [], "recent": []}
    assert run(st, "acquire", "a", "900", "x", now=0)["grant"] == 1

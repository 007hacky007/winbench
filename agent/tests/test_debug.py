from winbench_agent import debug


def test_stopped_pids_lists_debuggees_sitting_at_a_cdb_prompt(monkeypatch):
    monkeypatch.setattr(debug, "DBG_PIDS", {"s23": 8428, "s31": 8872, "s32": 2592})
    monkeypatch.setattr(debug, "AT_PROMPT", {"s23": True, "s31": False, "s32": True})
    assert debug.stopped_pids() == {8428: "s23", 2592: "s32"}

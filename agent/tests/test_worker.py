import threading
import time

import pytest

from winbench_agent.worker import Worker


@pytest.fixture
def worker():
    w = Worker()
    w.start()
    yield w
    w.stop()


def test_call_runs_on_worker_thread_and_returns(worker):
    tid = worker.call(lambda: threading.get_ident())
    assert tid == worker.ident
    assert tid != threading.get_ident()


def test_call_reraises_and_records_last_error(worker):
    with pytest.raises(ZeroDivisionError):
        worker.call(lambda: 1 / 0)
    assert "ZeroDivisionError" in worker.last_error


def test_call_timeout(worker):
    with pytest.raises(TimeoutError):
        worker.call(time.sleep, 2, timeout=0.2)


def test_init_runs_first():
    seen = []
    w = Worker(init=lambda: seen.append("init"))
    w.start()
    try:
        w.call(lambda: seen.append("call"))
        assert seen == ["init", "call"]
    finally:
        w.stop()


def test_timed_out_call_does_not_block_later_calls():
    # a UI call can hang forever (e.g. UIA on a process stopped under the debugger); the worker must give later
    # calls a fresh thread instead of queueing them behind the stuck one until the agent is restarted
    w = Worker()
    w.start()
    gate = threading.Event()
    try:
        with pytest.raises(TimeoutError):
            w.call(gate.wait, timeout=0.2)
        t0 = time.monotonic()
        assert w.call(lambda: "ok", timeout=2) == "ok"
        assert time.monotonic() - t0 < 1
        assert w.respawns == 1
        assert w.is_alive()
    finally:
        gate.set()
        w.stop()


def test_respawn_runs_init_again_on_the_new_thread():
    seen = []
    w = Worker(init=lambda: seen.append(threading.get_ident()))
    w.start()
    gate = threading.Event()
    try:
        with pytest.raises(TimeoutError):
            w.call(gate.wait, timeout=0.2)
        new_tid = w.call(lambda: threading.get_ident(), timeout=2)
        assert len(seen) == 2 and seen[1] == new_tid and seen[0] != seen[1]
    finally:
        gate.set()
        w.stop()


def test_calls_queued_behind_a_stuck_call_run_on_the_replacement():
    w = Worker()
    w.start()
    gate = threading.Event()
    results = []
    try:
        # a long-timeout call gets stuck; a second caller queues behind it with a short timeout
        t_stuck = threading.Thread(target=lambda: results.append(("stuck", _safe(w.call, gate.wait, timeout=5))))
        t_stuck.start()
        time.sleep(0.1)
        with pytest.raises(TimeoutError):
            w.call(lambda: "second", timeout=0.3)
        # the replacement thread is up: new calls work, and the stuck one still resolves when the gate opens
        assert w.call(lambda: "third", timeout=2) == "third"
        gate.set()
        t_stuck.join(timeout=5)
        assert results == [("stuck", True)]
    finally:
        gate.set()
        w.stop()


def _safe(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except Exception as e:  # noqa: BLE001
        return repr(e)

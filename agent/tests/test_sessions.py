import shlex
import sys
import time

import pytest

from winbench_agent.sessions import ProcSession, SessionStore

LOOP = (
    "import sys\n"
    "print('ready', flush=True)\n"
    "for line in sys.stdin:\n"
    "    print('got', line.strip(), flush=True)\n"
    "    if line.strip() == 'quit':\n"
    "        break\n"
    "print('bye', flush=True)\n"
)


def script(tmp_path):
    p = tmp_path / "loop.py"
    p.write_text(LOOP)
    return p


def argv(tmp_path):
    return [sys.executable, "-u", str(script(tmp_path))]


@pytest.fixture
def session(tmp_path):
    s = ProcSession(argv(tmp_path))
    yield s
    s.close()


def test_send_until_prompt(session):
    r = session.send("hello\n", until=r"^got hello$", timeout=5)
    assert r["matched"] is True
    assert "got hello" in r["output"]
    assert r["alive"] is True


def test_send_timeout_returns_partial(session):
    r = session.send("x\n", until=r"never-matches", timeout=0.5)
    assert r["matched"] is False
    assert "got x" in r["output"]


def test_read_returns_only_new_output(session):
    session.send("a\n", until=r"^got a$", timeout=5)
    assert "got a" not in session.read(timeout=0.2)
    session.send("b\n", until=r"^got b$", timeout=5)


def test_close_sends_and_reaps(session):
    r = session.close("quit\n")
    assert r["exit"] == 0
    assert session.alive is False


def test_send_after_exit_reports_dead(tmp_path):
    s = ProcSession(argv(tmp_path))
    s.send("quit\n", until=r"^bye$", timeout=5)
    r = s.send("more\n", until=r"x", timeout=0.5)
    assert r["alive"] is False
    s.close()


def test_send_reports_earlier_output_separately_and_matches_only_new_prompt(tmp_path):
    s = ProcSession(argv(tmp_path))
    s.send("", until=r"^ready$", timeout=5)
    r1 = s.send("a\n", until=r"never", timeout=0.05)  # returns around the time "got a" arrives
    time.sleep(0.5)
    r2 = s.send("b\n", until=r"^got b$", timeout=5)
    assert r2["matched"] is True
    assert "got b" in r2["output"] and "got a" not in r2["output"]
    assert ("got a" in r2["earlier"]) or ("got a" in r1["output"])
    s.close("quit\n")


def test_session_accepts_string_command_line(tmp_path):
    s = ProcSession(" ".join(shlex.quote(a) for a in argv(tmp_path)), shell_string=True)
    assert s.send("", until=r"^ready$", timeout=5)["matched"]
    s.close("quit\n")


def test_store_limits_and_ids(tmp_path):
    st = SessionStore(limit=4)
    try:
        ids = [st.open(argv(tmp_path)) for _ in range(4)]
        assert ids == ["s1", "s2", "s3", "s4"]
        with pytest.raises(RuntimeError, match="too many"):
            st.open(argv(tmp_path))
        with pytest.raises(KeyError, match="unknown session s9"):
            st.get("s9")
        assert st.get("s2").pid > 0
        assert len(st.list()) == 4 and st.list()[0]["sid"] == "s1"
        st.close("s1", "quit\n")
        assert [d["sid"] for d in st.list()] == ["s2", "s3", "s4"]
        assert st.open(argv(tmp_path)) == "s5"
    finally:
        st.close_all()
    assert st.list() == []

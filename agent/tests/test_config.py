import importlib

import pytest


def _reload(monkeypatch, home):
    monkeypatch.setenv("WINBENCH_HOME", str(home))
    import winbench_agent.config as c

    return importlib.reload(c)


def test_load_token_strips(tmp_path, monkeypatch):
    (tmp_path / "token").write_text("abc123\n")
    c = _reload(monkeypatch, tmp_path)
    assert c.load_token() == "abc123"


def test_load_token_missing_mentions_path(tmp_path, monkeypatch):
    c = _reload(monkeypatch, tmp_path)
    with pytest.raises(FileNotFoundError, match="token"):
        c.load_token()

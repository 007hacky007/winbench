import logging


def test_setup_logging_writes_to_a_file(tmp_path):
    from winbench.__main__ import setup_logging

    path = tmp_path / "server.log"
    setup_logging(path)
    logging.getLogger("winbench.tools").warning("hello from the test")
    for h in logging.getLogger().handlers:
        h.flush()
    assert "hello from the test" in path.read_text()

import pytest

from winbench_agent.files import delete, ls, read_text, write_text


def test_write_read_ls_delete(tmp_path):
    p = tmp_path / "a" / "b.txt"
    r = write_text(str(p), "héllo\nworld")
    assert r["size"] == len("héllo\nworld".encode("utf-8"))
    assert read_text(str(p))["text"] == "héllo\nworld"
    entries = ls(str(tmp_path))
    assert [e["name"] for e in entries] == ["a"] and entries[0]["type"] == "dir"
    files = ls(str(tmp_path / "a"))
    assert files[0]["name"] == "b.txt" and files[0]["type"] == "file" and files[0]["size"] == r["size"]
    assert delete(str(tmp_path / "a"))["deleted"] == str(tmp_path / "a")
    assert not p.exists()


def test_read_text_tail_truncates(tmp_path):
    p = tmp_path / "big.txt"
    p.write_text("0123456789" * 1000)
    r = read_text(str(p), max_bytes=100, tail=True)
    assert r["truncated"] is True and len(r["text"]) == 100 and r["size"] == 10000


def test_read_text_head_truncates(tmp_path):
    p = tmp_path / "big.txt"
    p.write_text("abc" * 1000)
    r = read_text(str(p), max_bytes=30)
    assert r["truncated"] is True and r["text"] == "abc" * 10


def test_read_text_bom(tmp_path):
    p = tmp_path / "bom.txt"
    p.write_bytes("\ufeffhi".encode("utf-8"))
    r = read_text(str(p))
    assert r["text"] == "hi" and r["encoding"] == "utf-8-sig"


def test_read_text_missing(tmp_path):
    with pytest.raises(FileNotFoundError):
        read_text(str(tmp_path / "nope"))


def test_delete_refuses_protected():
    for p in ("C:\\", "C:\\Windows", "C:\\ProgramData\\winbench", "c:/windows/"):
        with pytest.raises(PermissionError):
            delete(p)


@pytest.mark.parametrize(
    "p",
    ["/", "\\", "C:/", "c:\\", "C:\\Windows\\System32", "C:\\Windows.", "C:\\ProgramData\\winbench\\agent",
     "C:\\Users\\admin", "C:\\Users", "C:\\Program Files", "\\\\?\\C:\\Windows", "C:\\bench\\..\\Windows", "."],
)
def test_is_protected_covers_roots_subtrees_and_normalisation(p):
    # predicate only: never call delete() with these paths in a test
    from winbench_agent.files import is_protected

    assert is_protected(p) is True


def test_is_protected_allows_bench_files():
    from winbench_agent.files import is_protected

    assert is_protected("C:\\bench\\x.exe") is False
    assert is_protected("C:\\Users\\admin\\Downloads\\x.msi") is False
    assert is_protected("C:\\dumps\\a.dmp") is False
    assert is_protected("C:\\Program Files\\Sample Vendor\\Sample App\\x.exe") is False

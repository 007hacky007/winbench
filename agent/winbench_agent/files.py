"""Small file operations for the model. Import-safe on any OS."""

import ntpath
import os
import shutil
import time

# Exact matches (and all of their ancestors) are refused; SUBTREES are refused with everything below them.
PROTECTED = {"c:\\", "c:\\windows", "c:\\programdata\\winbench", "c:\\users", "c:\\users\\admin", "c:\\program files",
             "c:\\program files (x86)", "c:\\programdata"}
PROTECTED_SUBTREES = {"c:\\windows", "c:\\programdata\\winbench"}


def _norm(path: str) -> str:
    p = str(path).strip()
    if p.startswith("\\\\?\\"):
        p = p[4:]
    p = p.replace("/", "\\")
    if not ntpath.isabs(p) or p.startswith("\\") and not p.startswith("\\\\"):
        # relative, or drive-less root like "\" or "/": anchor on the system drive
        p = ntpath.join("C:\\", p.lstrip("\\")) if p not in ("", ".") else "C:\\"
    p = ntpath.normpath(p).lower()
    # Windows ignores trailing dots and spaces in every path component ("C:\Windows." is C:\Windows)
    p = "\\".join(c.rstrip(". ") for c in p.split("\\")).rstrip("\\")
    if len(p) == 2 and p.endswith(":"):
        p += "\\"
    return p


def is_protected(path: str) -> bool:
    p = _norm(path)
    if p in PROTECTED:
        return True
    if any(q.startswith(p.rstrip("\\") + "\\") for q in PROTECTED):  # an ancestor of a protected path (e.g. a drive root)
        return True
    return any(p == s or p.startswith(s + "\\") for s in PROTECTED_SUBTREES)


def ls(path: str) -> list[dict]:
    out = []
    with os.scandir(path) as it:
        for e in sorted(it, key=lambda e: (not e.is_dir(), e.name.lower())):
            try:
                st = e.stat()
                out.append(
                    {
                        "name": e.name,
                        "type": "dir" if e.is_dir() else "file",
                        "size": 0 if e.is_dir() else st.st_size,
                        "mtime": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime)),
                    }
                )
            except OSError:
                out.append({"name": e.name, "type": "?", "size": 0, "mtime": ""})
    return out


def read_text(path: str, max_bytes: int = 65536, tail: bool = False) -> dict:
    size = os.path.getsize(path)
    with open(path, "rb") as fh:
        if tail and size > max_bytes:
            fh.seek(size - max_bytes)
            data = fh.read(max_bytes)
        else:
            data = fh.read(max_bytes)
    encoding = "utf-8"
    if data.startswith(b"\xef\xbb\xbf"):
        encoding = "utf-8-sig"
    elif data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        encoding = "utf-16"
    text = data.decode(encoding, errors="replace")
    return {"text": text, "size": size, "truncated": size > max_bytes, "encoding": encoding}


def write_text(path: str, text: str) -> dict:
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    data = text.encode("utf-8")
    with open(path, "wb") as fh:
        fh.write(data)
    return {"path": path, "size": len(data)}


def delete(path: str) -> dict:
    if is_protected(path):
        raise PermissionError(f"refusing to delete protected path {path}")
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path)
    else:
        os.unlink(path)
    return {"deleted": path}

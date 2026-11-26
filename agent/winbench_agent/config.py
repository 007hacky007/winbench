"""Paths and constants for the in-VM winbench agent."""

import os
from pathlib import Path

BASE_DIR = Path(os.environ.get("WINBENCH_HOME", r"C:\ProgramData\winbench"))
TOKEN_PATH = BASE_DIR / "token"
LOG_PATH = BASE_DIR / "agent.log"
PORT = 8765
BENCH_DIR = r"C:\bench"
DUMP_DIR = r"C:\dumps"
SYMBOL_DIR = r"C:\symbols"
SYMBOL_PATH = f"srv*{SYMBOL_DIR}*https://msdl.microsoft.com/download/symbols"


def load_token() -> str:
    try:
        token = TOKEN_PATH.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        raise FileNotFoundError(f"agent token file missing: {TOKEN_PATH}") from None
    if not token:
        raise ValueError(f"agent token file is empty: {TOKEN_PATH}")
    return token

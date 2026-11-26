"""python -m winbench : run the MCP server over stdio (what pi and Claude Code launch)."""

import atexit
import logging
import logging.handlers
import os
import sys
from pathlib import Path

from .config import SERVER_LOG
from . import tools
from .tools import get_tunnel, mcp


def setup_logging(path: Path = SERVER_LOG) -> None:
    """Log to stderr (pi shows it while debugging) and to a rotating file (pi keeps no record of a server's stderr,
    so after a failure the file is the only trace of what the server saw)."""
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stderr)]
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.handlers.RotatingFileHandler(path, maxBytes=1_000_000, backupCount=2, encoding="utf-8"))
    except OSError:
        pass
    logging.basicConfig(
        level=logging.INFO, handlers=handlers, format="%(asctime)s %(name)s %(levelname)s: %(message)s", force=True
    )


def main() -> int:
    setup_logging()
    logging.getLogger("winbench").info("server starting pid=%s cwd=%s", os.getpid(), os.getcwd())
    atexit.register(lambda: get_tunnel().stop())
    atexit.register(lambda: tools._lease.close() if tools._lease is not None else None)  # free the VM for the queue
    mcp.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())

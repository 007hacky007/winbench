#!/usr/bin/env python3
"""Drive the winbench MCP server over stdio exactly as pi does and call a few tools (no model involved)."""

import asyncio
import os
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PYTHON = os.path.join(REPO, "server", ".venv", "bin", "python")

CALLS = [
    ("vm_status", {}),
    ("list_windows", {}),
    ("run", {"cmd": "whoami"}),
    ("screenshot", {}),
    ("ls", {"remote_path": "C:\\bench"}),
]


def text_of(result) -> str:
    parts = []
    for c in result.content:
        parts.append(getattr(c, "text", None) or f"<{c.type}>")
    return "\n".join(parts)


async def main() -> int:
    # pass the full environment so WINBENCH_* overrides reach the server (the SDK default is a minimal env)
    params = StdioServerParameters(command=PYTHON, args=["-m", "winbench"], env=dict(os.environ))
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            print(f"{len(tools.tools)} tools")
            failures = 0
            for name, args in CALLS:
                r = await session.call_tool(name, args)
                out = text_of(r)
                is_err = getattr(r, "is_error", None) or getattr(r, "isError", False)
                bad = bool(is_err) or out.startswith("agent not reachable") or out.startswith("error (") or out.startswith("gate error")
                failures += int(bad)
                print(f"--- {name}{' FAILED' if bad else ''}\n{out[:600]}")
            return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

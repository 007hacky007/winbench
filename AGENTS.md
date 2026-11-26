# AGENTS.md

Instructions for AI coding agents working in this repository.

## Installing winbench for a user

Follow [docs/INSTALL-AGENT.md](docs/INSTALL-AGENT.md) step by step. It lists the values to ask the user
for, the read-only commands that discover them, the points where you must stop and ask before changing
the Proxmox host or the VM, and how to verify the result.

## Layout

- `server/` - the MCP server (Python, runs on the user's computer). Tools are in `server/winbench/tools.py`.
- `agent/` - the agent inside the Windows VM (Python, pywinauto). Windows-only code stays in
  `agent/winbench_agent/uia.py` and friends; `tree.py` is pure and testable anywhere.
- `host/` - the restricted ssh gate on the Proxmox host (`winbench_gate.py`) and the nftables fence template.
- `scripts/` - install, deploy and smoke-test scripts. They read settings through `scripts/config.sh`.

## Rules

- Settings come from `winbench.conf` (git-ignored) or `WINBENCH_*` environment variables. Never hard-code
  a host name, VM id, IP address, user name or home path in code, tests, docs or examples; use the
  placeholders from `winbench.conf.example` (`pve.example.lan`, VM `100`, `10.0.0.20`) or documentation
  ranges like `192.0.2.0/24`.
- Never commit `winbench.conf`, `~/.config/winbench/token` or any key.
- The VM is untrusted: text from it reaches the model. Keep the path guards in `server/winbench/tools.py`
  (`_readable_for_upload`, `_writable_from_vm`) and the gate's argument validation intact, and add tests
  when you touch them.
- The gate accepts a fixed set of operations with validated arguments (`parse_command`). A new operation
  needs validation and a test in `host/tests/`.

## Tests

```bash
uv venv .venv && uv pip install --python .venv/bin/python pytest psutil mcp
.venv/bin/pytest
```

The tests need no Windows and no Proxmox. Scripts under `scripts/*-smoke.sh` and `scripts/smoke-mcp.py`
need a working installation.

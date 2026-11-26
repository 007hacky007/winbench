"""python -m winbench.doctor : check every link in the chain Mac -> host gate -> tunnel -> agent -> desktop."""

import shutil
import subprocess
import sys

from .client import AgentClient
from .config import AGENT_URL, load_token
from .gate import Gate, Tunnel


def main() -> int:
    failures = 0

    def report(name: str, ok: bool, detail: str = "") -> None:
        nonlocal failures
        failures += 0 if ok else 1
        print(f"{'ok  ' if ok else 'FAIL'} {name}" + (f": {detail}" if detail else ""))

    try:
        status = Gate().run("status", timeout=30)
        report("gate status", "status: running" in status, status.strip().replace("\n", "; "))
    except Exception as e:  # noqa: BLE001
        report("gate status", False, str(e))

    tunnel = Tunnel()
    up = tunnel.ensure()
    report("tunnel", up, f"127.0.0.1:{tunnel.local_port}")

    client = None
    if up:
        try:
            client = AgentClient(AGENT_URL, load_token())
            h = client.health()
            report("agent health", h.get("ok") and h.get("user") == "admin" and not h.get("worker_init_error"),
                   f"user={h.get('user')} session={h.get('session')} screen={h.get('screen')} init_error={h.get('worker_init_error')}")
            defender = h.get("defender", "unknown")
            report("defender off", defender == "off",
                   defender if defender == "off" else f"{defender}: Microsoft Defender is running and may quarantine or slow down "
                   "the builds you test; turn it off in the VM (see README) and re-take the clean snapshot.")
        except Exception as e:  # noqa: BLE001
            report("agent health", False, str(e))
            client = None
    else:
        report("agent health", False, "no tunnel")

    if client is not None:
        try:
            tree = client.rpc("screen_describe", max_nodes=20)
            report("screen_describe", "Windows:" in tree, tree.splitlines()[1].strip() if tree.count("\n") else "")
        except Exception as e:  # noqa: BLE001
            report("screen_describe", False, str(e))
        try:
            r = client.rpc("run", cmd="whoami")
            report("run whoami", "admin" in r.get("stdout", ""), r.get("stdout", "").strip())
        except Exception as e:  # noqa: BLE001
            report("run whoami", False, str(e))
    else:
        report("screen_describe", False, "skipped")
        report("run whoami", False, "skipped")

    # Each client that is installed must have winbench registered; a client that is not installed is skipped.
    for name, argv in (("pi", ["pi", "mcp", "list"]), ("Claude Code", ["claude", "mcp", "get", "winbench"])):
        if shutil.which(argv[0]) is None:
            print(f"skip {name} registration: {argv[0]} not installed")
            continue
        try:
            out = subprocess.run(argv, capture_output=True, text=True, timeout=60).stdout
            report(f"{name} registration", "winbench" in out,
                   " ".join(argv) + ("" if "winbench" in out else " does not mention winbench (scripts/install-mac.sh)"))
        except Exception as e:  # noqa: BLE001
            report(f"{name} registration", False, str(e))

    tunnel.stop()
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())

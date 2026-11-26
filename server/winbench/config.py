"""Client-side settings for the winbench MCP server: winbench.conf (see winbench.conf.example) plus environment."""

import os
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
TOKEN_PATH = Path.home() / ".config" / "winbench" / "token"
SHOTS_DIR = Path.home() / "winbench" / "shots"
DUMPS_DIR = Path.home() / "winbench" / "dumps"
SERVER_LOG = Path.home() / "winbench" / "server.log"  # pi does not keep the MCP server's stderr; this file does

DEFAULTS = {
    "WINBENCH_PVE_HOST": "",
    "WINBENCH_VMID": "",
    "WINBENCH_VM_IP": "",
    "WINBENCH_GATE_KEY": "~/.ssh/winbench_gate",
    "WINBENCH_AGENT_PORT": "8765",
    "WINBENCH_TUNNEL_PORT": "18765",
}


def config_path() -> Path | None:
    """WINBENCH_CONFIG, else winbench.conf in the repo, else ~/.config/winbench/winbench.conf."""
    env = os.environ.get("WINBENCH_CONFIG")
    if env:
        return Path(env).expanduser()
    for p in (REPO / "winbench.conf", Path.home() / ".config" / "winbench" / "winbench.conf"):
        if p.is_file():
            return p
    return None


def parse_conf(text: str) -> dict[str, str]:
    """KEY=value lines (the subset of shell syntax the scripts also source): comments, blank lines, optional
    quotes around the value."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        out[key.strip().removeprefix("export ").strip()] = value
    return out


def load_settings() -> dict[str, str]:
    settings = dict(DEFAULTS)
    path = config_path()
    if path is not None and path.is_file():
        settings.update(parse_conf(path.read_text(encoding="utf-8")))
    for key in settings:
        if os.environ.get(key):
            settings[key] = os.environ[key]
    return settings


SETTINGS = load_settings()
CONFIG_FILE = config_path()

# The gate is reached with ONLY the restricted key: ssh is run with -F /dev/null, IdentitiesOnly and no agent,
# so the user's ssh config and agent-loaded root keys can never widen it. GATE_PREFIX is empty in normal use
# (the forced command supplies the gate); a human testing with an unrestricted key can set it.
GATE_HOST = os.environ.get("WINBENCH_GATE_HOST") or SETTINGS["WINBENCH_PVE_HOST"]
GATE_KEY = Path(SETTINGS["WINBENCH_GATE_KEY"]).expanduser()
GATE_PREFIX = os.environ.get("WINBENCH_GATE_PREFIX", "")
TUNNEL_PORT = int(SETTINGS["WINBENCH_TUNNEL_PORT"])
AGENT_REMOTE = f"{SETTINGS['WINBENCH_VM_IP']}:{SETTINGS['WINBENCH_AGENT_PORT']}"
AGENT_URL = f"http://127.0.0.1:{TUNNEL_PORT}"


def missing_settings() -> list[str]:
    return [k for k in ("WINBENCH_PVE_HOST", "WINBENCH_VM_IP") if not (GATE_HOST if k == "WINBENCH_PVE_HOST" else SETTINGS[k])]


def require_settings() -> None:
    missing = missing_settings()
    if missing:
        where = CONFIG_FILE or (REPO / "winbench.conf")
        raise RuntimeError(f"winbench is not configured: set {', '.join(missing)} in {where} (see winbench.conf.example)")


def images_enabled() -> bool:
    """Image mode (WINBENCH_IMAGES=1): screenshots come back as image content too. On for clients whose model can see
    images (Claude Code), off for text-only models, which would choke on an image block."""
    return os.environ.get("WINBENCH_IMAGES", "").strip() == "1"


IMAGES = images_enabled()


def lease_enabled() -> bool:
    """Multi-session lease on the host gate (default on). WINBENCH_LEASE=off skips it: only for a setup where a single
    session ever uses the VM, or a host gate that has no lease op yet."""
    return os.environ.get("WINBENCH_LEASE", "").strip().lower() not in ("off", "0", "no", "false")


LEASE = lease_enabled()


def load_token() -> str:
    try:
        token = TOKEN_PATH.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        raise FileNotFoundError(f"winbench token missing: {TOKEN_PATH} (run scripts/install-mac.sh)") from None
    if not token:
        raise ValueError(f"winbench token file is empty: {TOKEN_PATH}")
    return token

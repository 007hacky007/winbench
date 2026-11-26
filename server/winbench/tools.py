"""MCP tools for pi and Claude Code. Thin wrappers around the agent client and the host gate; text out, plus screenshot
images in image mode (config.IMAGES)."""

import base64
import functools
import logging
import os
import time
from datetime import datetime
from pathlib import Path

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ImageContent, TextContent

from .client import AgentClient, AgentError, AgentUnreachable
from . import config
from .config import AGENT_URL, DUMPS_DIR, SHOTS_DIR, load_token
from .gate import Gate, GateError, Tunnel
from .lease import DEFAULT_IDLE_MIN, MAX_IDLE_MIN, Lease, LeaseBusy, LeaseUnavailable, describe_view, sanitize_label

log = logging.getLogger("winbench.tools")

INSTRUCTIONS = """winbench: a Windows 11 test VM (user 'admin' with admin rights, work folder C:\\bench).
Typical loop: upload(local_exe) -> start(path) -> wait_for(window=...) -> screen_describe() -> ui_click/type_text/keys
-> screen_describe() again -> crashes()/analyze_dump()/dbg_* when something breaks.
screen_describe returns the UI as text with element ids (e1, e2, ...). Ids are valid only until the next
screen_describe; after any action that changes the screen, call screen_describe again before using ids.
For big windows use screen_describe(interactive_only=true): only the controls you can act on, and only the dialog
while a modal one is open. Use ui_scroll to reach list/tree items that are scrolled out of view.
Use screen_ocr for custom-drawn UI that screen_describe does not show. Coordinates are screen pixels.
vm_rollback("clean") resets the whole VM to its clean state (about one minute).
Failures come back as tool errors with the reason: read the text. When something is "not found" or "no window
matching", the message lists what exists; compare the spelling character by character before retrying, and never
repeat an identical failing call. upload's local_path is resolved on the Mac relative to the MCP server's working
directory, so pass absolute paths. The agent itself is pythonw.exe running as Scheduled Task winbench-agent: never
kill it with run/taskkill/Stop-Process; use agent_restart. "agent not reachable" means your call did not run; follow
the message (it restarts the agent for you when possible) and then repeat the call once.
A process stopped in the debugger (after dbg_open, a breakpoint or break_first) is frozen: list_windows marks its
windows "[stopped in debugger sN]" and screen_describe/ui_*/focus_window on them are refused instead of hanging.
Let it run with dbg_cmd(sN, 'g') (or dbg_close) before driving its UI; close sessions you no longer need.
The VM is shared by several sessions (other Claude Code / pi windows, other projects). The first VM tool call takes
the lease when the VM is free; when another session holds it, VM tools fail with "in use by another session" and
you are queued: wait with vm_lock(wait_s=...) or poll vm_lock_status, and do not retry tools in a loop. Call
vm_unlock as soon as you are done with the VM. The lease is released by itself when this session uses no VM
tool for its idle limit (15 min by default); time spent on other work counts as idle. So BEFORE anything long
between VM steps (a build, a big test run, a long investigation) call vm_lock(idle_minutes=N) with N above the
expected duration (max 240), or the next session in the queue may get the VM and roll it back or close your
programs. If a result says another session used the VM since, re-check its state before continuing.
Never vm_lock(steal=true) unless the user says so."""

IMAGE_INSTRUCTIONS = """screenshot (and vm_screenshot_host) return the image itself: use it to check layout, rendering and custom-drawn
UI, but keep driving the UI through screen_describe ids, which are exact where pixel guesses are not."""


def build_instructions(images: bool) -> str:
    return INSTRUCTIONS + ("\n" + IMAGE_INSTRUCTIONS if images else "")


mcp = MCPServer("winbench", instructions=build_instructions(config.IMAGES))

_tunnel: Tunnel | None = None
_gate: Gate | None = None
_lease: Lease | None = None

# tools that work without holding the lease: they only read shared state or manage the lease itself
LEASE_FREE = {"vm_status", "vm_snapshots", "vm_screenshot_host", "vm_lock", "vm_unlock", "vm_lock_status"}


def get_tunnel() -> Tunnel:
    global _tunnel
    if _tunnel is None:
        config.require_settings()
        _tunnel = Tunnel()
    return _tunnel


def get_gate() -> Gate:
    global _gate
    if _gate is None:
        config.require_settings()
        _gate = Gate()
    return _gate


def get_lease() -> Lease:
    global _lease
    if _lease is None:
        _lease = Lease(get_gate, enabled=config.LEASE)
    return _lease


# Set after an agent call failed. The tunnel's local port answers even when the agent behind it is dead (ssh accepts
# locally, the remote connect fails only after the request is sent), so a dead agent would otherwise cost every call
# its full timeout. With the flag set, or right after a new tunnel, get_client() probes /health (5 s) first.
_suspect = False


def get_client() -> AgentClient:
    global _suspect
    tunnel = get_tunnel()
    if not tunnel.ensure():
        raise AgentUnreachable("ssh tunnel to the VM agent could not be established")
    client = AgentClient(AGENT_URL, load_token())
    if getattr(tunnel, "fresh", False) or _suspect:
        try:
            client.health()
        except AgentUnreachable as e:
            raise AgentUnreachable(f"health probe failed: {e}; the agent process is probably not running in the VM") from None
        tunnel.fresh = False
        _suspect = False
    return client


def _vm_status_line() -> str:
    try:
        out = get_gate().run("status", timeout=30)
        return "; ".join(line.strip() for line in out.splitlines() if line.strip())
    except GateError as e:
        return f"unknown (gate failed: {e})"


def _probe_agent() -> str:
    """One line about the winbench agent as seen from the Mac through the tunnel; never raises."""
    try:
        if not get_tunnel().ensure():
            return "down (ssh tunnel could not be established)"
        h = AgentClient(AGENT_URL, load_token()).health()
        return f"ok (pid {h.get('pid')}, up {int(h.get('uptime_s') or 0)} s, defender {h.get('defender', '?')})"
    except Exception as e:  # noqa: BLE001
        return f"down ({e})"


def _recover_agent(reason: object) -> str:
    """The agent did not answer: drop the tunnel, ask the host to start the agent's Scheduled Task (works even when
    the agent process is gone), wait for it, and tell the model exactly what happened."""
    global _suspect
    _suspect = True
    try:
        get_tunnel().stop()  # a wedged tunnel must not survive; the next call rebuilds it
    except Exception:  # noqa: BLE001
        pass
    status = _vm_status_line()
    try:
        get_gate().run("agent-start", timeout=45)
    except GateError as e:
        return (
            f"agent not reachable ({reason}). VM: {status}. Could not restart the agent through the host ({e}). "
            "Wait 30 s and retry, or use vm_reset / vm_screenshot_host."
        )
    waited = _wait_agent(60)
    return (
        f"agent not reachable ({reason}): the agent process was down, restarted it through the host: {waited}. "
        f"VM: {status}. Your call did NOT run; repeat it."
    )


def agent_tool(fn):
    """Every failure becomes a ToolError (is_error=true with the full reason). Returning error text as a normal result
    was read as success by the model's scripts; an unexpected exception would otherwise reach it as the bare
    'Error executing tool <name>'."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        global _suspect
        try:
            regain = get_lease().ensure() if fn.__name__ not in LEASE_FREE else ""
            result = fn(*args, **kwargs)
        except LeaseBusy as e:
            raise ToolError(str(e)) from None
        except LeaseUnavailable as e:
            raise ToolError(f"lease error: {e}") from None
        except AgentUnreachable as e:
            log.warning("%s: agent unreachable: %s", fn.__name__, e)
            raise ToolError(_recover_agent(e)) from None
        except AgentError as e:
            log.info("%s: %s: %s", fn.__name__, e.type, e)
            hint = ""
            if e.type == "TimeoutError" and "desktop operation" in str(e):
                hint = (
                    ". A UI call hangs when a window belongs to a process stopped under the debugger: check "
                    "dbg_sessions and let it run with dbg_cmd(session, 'g') or dbg_close before retrying"
                )
            raise ToolError(f"error ({e.type}): {e}{hint}") from None
        except GateError as e:
            log.warning("%s: %s", fn.__name__, e)
            raise ToolError(f"gate error: {e}") from None
        except ToolError:
            raise
        except Exception as e:  # noqa: BLE001
            log.exception("%s failed", fn.__name__)
            raise ToolError(f"{fn.__name__} failed: {type(e).__name__}: {e}") from None
        _suspect = False
        if fn.__name__ not in LEASE_FREE:
            result = _add_note(result, get_lease().waiting_note() + regain)
        return result

    return wrapper


def _add_note(result, note: str):
    """Append a lease note to a tool result, text or text+image."""
    if not note:
        return result
    if isinstance(result, str):
        return result + note
    if isinstance(result, list):
        return [TextContent(type="text", text=note.strip())] + result
    return result


# The VM runs untrusted programs whose UI text reaches the model, so a file path the model passes may come from
# a prompt injection. Never send secrets into the VM, and never let VM bytes land on shell startup files, keys,
# git hooks or launch agents on the Mac.
_SECRET_PATHS = (
    "~/.ssh", "~/.gnupg", "~/.aws", "~/.kube", "~/.docker", "~/.netrc", "~/.config/winbench", "~/.config/gh",
    "~/.claude", "~/Library/Keychains", "~/Library/Cookies",
)


def _fold(path: Path) -> tuple[str, ...]:
    return tuple(part.casefold() for part in path.parts)  # macOS volumes are case-insensitive: ~/.SSH is ~/.ssh


def _under(path: Path, root: Path) -> bool:
    p, r = _fold(path), _fold(root)
    return p[: len(r)] == r


def _secret_roots() -> list[Path]:
    roots = [Path(os.path.expanduser(p)).resolve() for p in _SECRET_PATHS]
    roots += [Path(config.GATE_KEY).expanduser().resolve(), config.TOKEN_PATH.resolve()]
    return roots


def _home_rel(path: Path) -> tuple[str, ...] | None:
    home = Path.home().resolve()
    return _fold(path)[len(_fold(home)):] if _under(path, home) else None


def _readable_for_upload(local_path: str) -> str:
    path = Path(os.path.expanduser(local_path)).resolve()
    rel = _home_rel(path)
    bad = any(_under(path, r) for r in _secret_roots())
    if rel:
        bad = bad or rel[0].startswith(".") or rel[0] == "library"  # dotfiles/config dirs and ~/Library hold secrets
    if bad:
        raise ToolError(f"refusing to upload {path}: it may hold credentials and the VM is untrusted")
    return str(path)


def _writable_from_vm(local_path: str) -> Path:
    """VM bytes may land in the dumps/shots folders, or as a NEW file elsewhere; never over an existing file outside
    them, inside any dot-folder (.git hooks, .vscode tasks, .config), in ~/Library, in this winbench checkout or the
    folder of its config file, or at a credential path."""
    path = Path(os.path.expanduser(local_path)).resolve()
    rel = _home_rel(path)
    conf = config.config_path()
    no_go = _secret_roots() + [config.REPO.resolve()] + ([conf.resolve().parent] if conf else [])
    bad = any(_under(path, r) for r in no_go) or any(x.startswith(".") for x in _fold(path))
    bad = bad or (rel is not None and rel[:1] == ("library",))
    if bad:
        raise ToolError(f"refusing to write VM data to {path}: pick a path under {DUMPS_DIR} or a project folder")
    if path.exists() and not any(_under(path, d.resolve()) for d in (DUMPS_DIR, SHOTS_DIR)):
        raise ToolError(f"refusing to overwrite {path} with VM data: delete it first or save under {DUMPS_DIR}")
    return path


def _stamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def _save_png(data: bytes, save_as: str | None, prefix: str = "shot") -> Path:
    path = _writable_from_vm(save_as) if save_as else SHOTS_DIR / f"{prefix}-{_stamp()}.png"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


# ---- formatters ----------------------------------------------------------


def fmt_windows(rows: list[dict]) -> str:
    out = []
    for w in rows:
        l, t, r, b = w["rect"]
        flag = " [minimized]" if w.get("minimized") else ""
        if w.get("stopped"):
            sid = w["stopped"]
            flag += f" [stopped in debugger {sid}: UI calls refused until dbg_cmd({sid}, 'g') or dbg_close]"
        out.append(f"0x{w['hwnd']:x} {w['title']} [{w['pid']}] ({l},{t}) {r - l}x{b - t}{flag}")
    return "\n".join(out) if out else "(no visible windows)"


def fmt_run(r: dict) -> str:
    head = f"exit={r.get('exit')} time={r.get('duration_s')}s"
    if r.get("timed_out"):
        head += " [timed out, process tree killed]"
    if r.get("truncated"):
        head += " [output truncated, tail kept]"
    parts = [head]
    if r.get("stdout"):
        parts.append("--- stdout\n" + r["stdout"].rstrip())
    if r.get("stderr"):
        parts.append("--- stderr\n" + r["stderr"].rstrip())
    return "\n".join(parts)


def fmt_processes(rows: list[dict]) -> str:
    out = []
    for p in rows:
        win = f" windows={p['windows']}" if p.get("windows") else ""
        out.append(f"{p['pid']:>6} {p['name']:<28} {p.get('rss_mb') or 0:>7} MB {p.get('exe') or ''}{win}")
    return "\n".join(out) if out else "(no matching processes)"


def fmt_ls(rows: list[dict]) -> str:
    out = []
    for e in rows:
        kind = "<DIR>" if e["type"] == "dir" else f"{e['size']:>12}"
        out.append(f"{e['mtime']} {kind:>12} {e['name']}")
    return "\n".join(out) if out else "(empty)"


def fmt_crashes(rows: list[dict]) -> str:
    if not rows:
        return "no crashes recorded in that window"
    out = []
    for c in rows:
        out.append(
            f"{c['time']} {c['exe']} (pid {c['pid']}) exception {c['exception']} in {c['module']}+{c['offset']}\n"
            f"  exe: {c['exe_path']}\n  module: {c['module_path']}\n  dump: {c['dump'] or '(none)'}\n"
            f"  wer: {', '.join(c['wer_report']) if c['wer_report'] else '(none)'}"
        )
    return "\n".join(out)


def fmt_events(rows: list[dict]) -> str:
    if not rows:
        return "no events"
    return "\n".join(f"{e['time']} [{e['level']}] {e['source']} ({e['id']}): {e['message']}" for e in rows)


def fmt_ocr(rows: list[dict]) -> str:
    if not rows:
        return "(no text recognised)"
    return "\n".join(f"({r['x']},{r['y']}) {r['w']}x{r['h']}: {r['text']}" for r in rows)


def fmt_modules(rows: list[dict]) -> str:
    return "\n".join(f"{m['base']:>16} {m['size']:>10} {m['path']}" for m in rows) if rows else "(no modules)"


def _wait_agent(timeout: float = 120) -> str:
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        try:
            if get_tunnel().ensure(wait_s=5):
                AgentClient(AGENT_URL, load_token()).health()
                return f"agent up after {int(time.monotonic() - t0)}s"
        except Exception:  # noqa: BLE001
            pass
        time.sleep(3)
    return f"agent still down after {int(timeout)}s (use vm_status / vm_screenshot_host)"


# ---- see the screen --------------------------------------------------------


@mcp.tool()
@agent_tool
def screen_describe(window: str | None = None, max_depth: int = 10, max_nodes: int = 300, interactive_only: bool = False) -> str:
    """Describe the screen as text: all visible windows, then the UI tree of the foreground window (or of `window`,
    a title substring or hwnd). Each line has an element id (e1, e2, ...) to use with ui_click/ui_invoke/ui_set_value/
    ui_scroll, plus its state where it has one: checked/unchecked/mixed, expanded/collapsed, selected, password,
    readonly, range=min..max, scroll v=..% h=..%, modal, key=<accelerator>, focused, disabled.
    interactive_only=true lists only controls you can act on and scrollable areas, flat, each with the name of the
    group it is in; when a modal dialog is open, only the dialog's controls. Much shorter for big windows.
    Call this first and again after every action that changes the screen; old ids become stale."""
    return get_client().rpc(
        "screen_describe", window=window, max_depth=max_depth, max_nodes=max_nodes, interactive_only=interactive_only
    )


@mcp.tool()
@agent_tool
def screen_ocr(region: list[int] | None = None) -> str:
    """Read text on screen with OCR, one line per text line with its centre (x,y) and size. Use for custom-drawn UI,
    canvases or images that screen_describe does not list. `region` = [left, top, right, bottom] in screen pixels."""
    return fmt_ocr(get_client().rpc("screen_ocr", region=region))


@mcp.tool()
@agent_tool
def screenshot(save_as: str | None = None, include_image: bool | None = None, annotate: bool = False):
    """Save a PNG screenshot of the VM desktop on the Mac (default ~/winbench/shots/) and return its path.
    Use screen_describe or screen_ocr to read the screen as text. include_image=true also returns the image itself
    (only useful for a model that can see images); when omitted it follows the server's image mode.
    annotate=true draws the boxes and ids (e1, e2, ...) of the last screen_describe onto the image (positions as of
    that describe), to match ids to what is visible."""
    r = get_client().rpc("screenshot", annotate_ids=bool(annotate))
    data = base64.b64decode(r["png_b64"])
    path = _save_png(data, save_as)
    note = f", {r['annotated']} elements marked" if annotate else ""
    if annotate and not r.get("annotated"):
        note = ", nothing marked: call screen_describe first"
    return _with_image(f"saved {path} ({r['width']}x{r['height']}{note})", r["png_b64"], include_image)


def _with_image(text: str, png_b64: str, include_image: bool | None):
    if include_image is None:
        include_image = config.IMAGES
    if include_image:
        return [TextContent(type="text", text=text), ImageContent(type="image", data=png_b64, mimeType="image/png")]
    return text


@mcp.tool()
@agent_tool
def list_windows() -> str:
    """List visible top-level windows: hwnd, title, pid, position and size."""
    return fmt_windows(get_client().rpc("list_windows"))


@mcp.tool()
@agent_tool
def wait_for(text: str | None = None, window: str | None = None, gone: bool = False, timeout: int = 30) -> str:
    """Wait until a window whose title contains `window` and/or an element whose name contains `text` appears
    (gone=true: disappears). Polls every 0.5 s up to `timeout` seconds. Cheaper than repeated screen_describe."""
    r = get_client().rpc("wait_for", text=text, window=window, gone=gone, timeout=timeout, _client_timeout=timeout + 45)
    state = "found" if r["found"] else "NOT found"
    return f"{state} after {r['elapsed_s']}s" + (f": {r['match']!r}" if r.get("match") else "")


# ---- act on the screen ----------------------------------------------------


@mcp.tool()
@agent_tool
def ui_click(element: str, button: str = "left", double: bool = False) -> str:
    """Click the centre of an element from the last screen_describe (e.g. "e7"). button: left|right. double=true for a double click."""
    r = get_client().rpc("ui_click", element=element, button=button, double=double)
    return f"clicked {r['clicked']} {r['name']!r} at {tuple(r['at'])}"


@mcp.tool()
@agent_tool
def ui_invoke(element: str) -> str:
    """Activate an element through UI Automation without moving the mouse (Invoke, Toggle, Expand or Select pattern).
    Good for buttons, checkboxes, menu items and tree/list items. Falls back to an error if unsupported; then use ui_click.
    Prefer ui_click when the action opens a modal dialog (some apps block Invoke until the dialog closes)."""
    r = get_client().rpc("ui_invoke", element=element)
    return f"invoked {r['element']} via {r['pattern']}"


@mcp.tool()
@agent_tool
def ui_set_value(element: str, text: str) -> str:
    """Set the text of an edit box / combo box element (replaces its content)."""
    r = get_client().rpc("ui_set_value", element=element, text=text)
    return f"set {r['element']} ({r['method']})"


@mcp.tool()
@agent_tool
def ui_scroll(element: str, direction: str = "down", amount: str = "page", count: int = 1, percent: float | None = None) -> str:
    """Scroll the scrollable area that contains an element (the element itself or its nearest scrollable ancestor,
    e.g. a list, tree or document) through UI Automation, without moving the mouse. direction: up|down|left|right,
    amount: page|line, `count` steps; or percent=0..100 to jump to a position along that axis.
    direction=into_view scrolls the element itself into view. Falls back to the mouse wheel when the area has no
    Scroll pattern. Call screen_describe afterwards: scrolled-in items get new ids."""
    r = get_client().rpc("ui_scroll", element=element, direction=direction, amount=amount, count=count, percent=percent)
    if r["method"] == "scroll-pattern":
        area = f" {r['area']!r}" if r.get("area") else ""
        return f"scrolled{area} via {r['element']}: now v={r['v_percent']}% h={r['h_percent']}% (-1 = not scrollable)"
    if r["method"] == "mouse-wheel":
        return f"no Scroll pattern; sent {r['notches']} wheel notches over {r['element']}"
    return f"scrolled {r['element']} into view"


@mcp.tool()
@agent_tool
def focus_window(window: str) -> str:
    """Bring a window to the foreground. `window` is a title substring or an hwnd like 0x701fa. When Windows refuses
    the normal activation (focus-stealing rules), it is forced through input-queue attachment."""
    r = get_client().rpc("focus_window", window=window)
    if r.get("method") == "failed":
        raise ToolError(f"could not bring 0x{r['hwnd']:x} {r['title']!r} to the foreground (foreground is {r.get('foreground')})")
    how = " (forced)" if r.get("method") == "forced" else ""
    return f"focused 0x{r['hwnd']:x} {r['title']!r}{how}"


@mcp.tool()
@agent_tool
def move_window(window: str, x: int | None = None, y: int | None = None, width: int | None = None,
                height: int | None = None, state: str | None = None) -> str:  # fmt: skip
    """Move and/or resize a top-level window (screen pixels; omitted values stay as they are), or set its state:
    maximize|minimize|restore. A maximized window is restored before a move. Good for testing layouts and minimum
    sizes. `window` is a title substring or an hwnd."""
    r = get_client().rpc("move_window", window=window, x=x, y=y, width=width, height=height, state=state)
    l, t, rr, b = r["rect"]
    return f"0x{r['hwnd']:x} now at ({l},{t}) {rr - l}x{b - t}, {r['state']}"


@mcp.tool()
@agent_tool
def close_window(window: str) -> str:
    """Close a window (sends WM_CLOSE; the app may show a save prompt). `window` is a title substring or hwnd."""
    r = get_client().rpc("close_window", window=window)
    return f"closed {r['closed']!r}"


@mcp.tool()
@agent_tool
def mouse(action: str, x: int, y: int, button: str = "left", delta: int = 0) -> str:
    """Raw mouse input at screen coordinates. action: click|double|right|move|down|up|scroll (scroll uses `delta` notches, positive = up)."""
    r = get_client().rpc("mouse", action=action, x=x, y=y, button=button, delta=delta)
    return f"{r['action']} at ({r['x']},{r['y']})"


@mcp.tool()
@agent_tool
def keys(combo: str) -> str:
    """Press a key or key combination: "enter", "ctrl+s", "alt+f4", "shift+tab", "win+r", "f5", "ctrl+shift+esc"."""
    r = get_client().rpc("keys", combo=combo)
    return f"sent {combo} ({r['sent']})"


@mcp.tool()
@agent_tool
def type_text(text: str, mode: str = "auto", delay_ms: int = 50) -> str:
    """Enter text into the focused control. mode=auto pastes it through the clipboard (exact, any Unicode, newlines ok;
    single characters are sent as a keystroke); mode=keys sends paced keystrokes instead, for controls that ignore
    paste (one key every delay_ms, 50 ms is safe). Click or focus the target first. For edit boxes, ui_set_value is
    the most direct option."""
    budget = len(text) * max(delay_ms, 1) / 1000.0 + 30
    r = get_client().rpc("type_text", text=text, delay_ms=delay_ms, mode=mode, _timeout=budget + 150, _client_timeout=budget + 180)
    note = f" ({r['note']})" if r.get("note") else ""
    return f"entered {r['typed']} characters via {r.get('mode', 'keys')}{note}"


# ---- files -------------------------------------------------------------------


@mcp.tool()
@agent_tool
def upload(local_path: str, remote_path: str | None = None) -> str:
    """Copy a file from the Mac into the VM (streamed, SHA-256 verified). remote_path defaults to C:\\bench\\<name>.
    Kill the running program first if you are replacing its exe."""
    local = _readable_for_upload(local_path)
    remote = remote_path or ("C:\\bench\\" + os.path.basename(local))
    r = get_client().put_file(local, remote)
    return f"uploaded {local} -> {r['path']} ({r['size']} bytes, sha256 {r['sha256'][:16]}...)"


@mcp.tool()
@agent_tool
def download(remote_path: str, local_path: str | None = None) -> str:
    """Copy a file from the VM to the Mac (default ~/winbench/dumps/<name>). Use for crash dumps and logs."""
    name = os.path.basename(remote_path.replace("\\", "/"))
    if not local_path and name in ("", ".", ".."):
        raise ToolError(f"cannot derive a file name from {remote_path!r}: pass local_path")
    local = str(_writable_from_vm(local_path or str(DUMPS_DIR / name)))
    r = get_client().get_file(remote_path, local)
    return f"downloaded {remote_path} -> {r['local_path']} ({r['size']} bytes)"


@mcp.tool()
@agent_tool
def ls(remote_path: str = "C:\\bench") -> str:
    """List a directory in the VM."""
    return fmt_ls(get_client().rpc("ls", path=remote_path))


@mcp.tool()
@agent_tool
def read_text(remote_path: str, max_bytes: int = 65536, tail: bool = False) -> str:
    """Read a text file in the VM (UTF-8/UTF-16 detected). tail=true returns the last max_bytes instead of the first."""
    r = get_client().rpc("read_text", path=remote_path, max_bytes=max_bytes, tail=tail)
    note = f" [truncated, file is {r['size']} bytes]" if r["truncated"] else ""
    return f"{remote_path} ({r['encoding']}){note}\n{r['text']}"


@mcp.tool()
@agent_tool
def write_text(remote_path: str, text: str) -> str:
    """Write a UTF-8 text file in the VM (parents created, existing file replaced)."""
    r = get_client().rpc("write_text", path=remote_path, text=text)
    return f"wrote {r['size']} bytes to {r['path']}"


@mcp.tool()
@agent_tool
def delete(remote_path: str) -> str:
    """Delete a file or directory tree in the VM (system folders are refused)."""
    return f"deleted {get_client().rpc('delete', path=remote_path)['deleted']}"


# ---- processes -------------------------------------------------------------


@mcp.tool()
@agent_tool
def run(cmd: str, cwd: str | None = None, timeout: int = 60, shell: str = "cmd") -> str:
    """Run a command in the VM and wait for it (returns exit code, stdout, stderr). shell: cmd|powershell.
    Runs as admin in the desktop session. For GUI programs that keep running use start() instead."""
    return fmt_run(get_client().rpc("run", cmd=cmd, cwd=cwd, timeout=timeout, shell=shell, _client_timeout=timeout + 30))


@mcp.tool()
@agent_tool
def start(path: str, args: str = "", cwd: str | None = None) -> str:
    """Start a program in the VM without waiting (returns its pid). Then wait_for(window=...) and screen_describe()."""
    r = get_client().rpc("start", path=path, args=args, cwd=cwd)
    return f"started pid {r['pid']}: {' '.join(r['argv'])}"


@mcp.tool()
@agent_tool
def processes(filter: str | None = None) -> str:
    """List processes (pid, name, memory, exe, window titles), optionally filtered by name substring or pid."""
    return fmt_processes(get_client().rpc("processes", filter=filter))


@mcp.tool()
@agent_tool
def kill(target: int | str) -> str:
    """Kill a process tree by pid or by image name (e.g. "myapp.exe")."""
    r = get_client().rpc("kill", target=target)
    return f"killed pids {r['killed']}" if r["killed"] else "nothing matched"


@mcp.tool()
@agent_tool
def modules(pid: int) -> str:
    """List modules loaded in a process with base addresses (to map crash offsets to the patched image)."""
    return fmt_modules(get_client().rpc("modules", pid=pid))


# ---- debugging ---------------------------------------------------------------


@mcp.tool()
@agent_tool
def crashes(since_minutes: int = 60) -> str:
    """List application crashes in the last N minutes: exe, faulting module + offset, exception code, full dump path, WER report."""
    return fmt_crashes(get_client().rpc("crashes", since_minutes=since_minutes))


@mcp.tool()
@agent_tool
def analyze_dump(dump_path: str) -> str:
    """Run cdb '!analyze -v' on a crash dump in the VM and return the analysis (stack, exception, faulting instruction)."""
    r = get_client().rpc("analyze_dump", dump_path=dump_path, _client_timeout=240)
    return r["output"]


@mcp.tool()
@agent_tool
def event_log(log: str = "Application", since_minutes: int = 60, source: str | None = None, max_events: int = 50) -> str:
    """Read Windows event log entries (log: Application|System), newest first."""
    return fmt_events(get_client().rpc("event_log", log=log, since_minutes=since_minutes, source=source, max_events=max_events))


@mcp.tool()
@agent_tool
def dbg_open(target: int | str, args: str = "") -> str:
    """Open a live cdb debugger session. target = pid (attach to a running process) or exe path (launch under the debugger,
    stopped at the initial breakpoint). Returns a session id for dbg_cmd/dbg_close and the debugger banner."""
    r = get_client().rpc("dbg_open", target=target, args=args, timeout=90, _client_timeout=150)
    return f"session {r['session']} (debuggee pid {r['pid']})\n{r['output']}"


@mcp.tool()
@agent_tool
def dbg_cmd(session: str, command: str, timeout: int = 60, break_first: bool = False) -> str:
    """Send one cdb command (e.g. "bp myapp+0x1234", "g", "k", "r", "dd rsp", "u rip", "lm") and return its output up to the
    next prompt. After "g" the call returns when a breakpoint/exception stops the target or after `timeout` seconds.
    break_first=true interrupts a running target before the command."""
    r = get_client().rpc("dbg_cmd", session=session, command=command, timeout=timeout, break_first=break_first, _client_timeout=timeout + 45)
    return r["output"]


@mcp.tool()
@agent_tool
def dbg_close(session: str, detach: bool = True) -> str:
    """Close a debugger session. detach=true leaves the program running (qd); detach=false terminates it (q)."""
    r = get_client().rpc("dbg_close", session=session, detach=detach)
    return f"closed {r['session']} ({'detached' if r['detached'] else 'terminated'}), cdb exit {r['exit']}"


# ---- VM lifecycle (host gate) ---------------------------------------------


@mcp.tool()
@agent_tool
def vm_status() -> str:
    """VM power state and uptime from the host, plus whether the winbench agent answers (qemu-agent is QEMU's own
    guest agent, not winbench). Works even when the in-VM agent is down."""
    host = [line for line in get_gate().run("status").strip().splitlines() if not line.startswith("winbench-agent:")]
    return "\n".join(host + [f"winbench-agent: {_probe_agent()}", f"lease: {_lease_line()}"])


def _lease_line() -> str:
    lease = get_lease()
    if not lease.enabled:
        return "off (WINBENCH_LEASE=off)"
    try:
        return describe_view(lease.status()).replace("\n", "; ")
    except Exception as e:  # noqa: BLE001
        return f"unknown ({e})"


@mcp.tool()
@agent_tool
def vm_snapshot(name: str) -> str:
    """Take a named VM snapshot (letters, digits, - and _). Instant on ZFS."""
    get_gate().run("snapshot", name, timeout=180)
    return f"snapshot {name!r} created"


@mcp.tool()
@agent_tool
def vm_snapshots() -> str:
    """List VM snapshots."""
    return get_gate().run("snapshots").strip()


@mcp.tool()
@agent_tool
def vm_rollback(name: str = "clean") -> str:
    """Roll the VM back to a snapshot (default "clean") and start it. Everything done since is lost. Waits for the agent.
    If you took newer snapshots with vm_snapshot, vm_delsnapshot them first (ZFS rolls back only to the latest one)."""
    get_gate().run("rollback", name, timeout=300)
    return f"rolled back to {name!r}; {_wait_agent()}"


@mcp.tool()
@agent_tool
def vm_reset() -> str:
    """Hard-reset the VM (like the reset button); a stopped VM is started instead. Use when the desktop is frozen.
    Waits for the agent to come back."""
    if "status: stopped" in get_gate().run("status", timeout=30):
        get_gate().run("start", timeout=60)
        return f"VM was stopped, started it; {_wait_agent()}"
    get_gate().run("reset", timeout=60)
    return f"reset sent; {_wait_agent()}"


@mcp.tool()
@agent_tool
def vm_start() -> str:
    """Start the VM if it is stopped (e.g. after a shutdown from inside Windows). Waits for the agent."""
    get_gate().run("start", timeout=60)
    return f"start sent; {_wait_agent()}"


PROTECTED_SNAPSHOTS = {"clean", "pre-winbench"}


@mcp.tool()
@agent_tool
def vm_delsnapshot(name: str) -> str:
    """Delete a snapshot you created with vm_snapshot. ZFS can only roll back to the most recent snapshot, so delete
    your own newer snapshots before vm_rollback("clean"). "clean" and "pre-winbench" are refused."""
    if name in PROTECTED_SNAPSHOTS:
        return f"refused: {name!r} is a protected snapshot"
    get_gate().run("delsnapshot", name, timeout=180)
    return f"deleted snapshot {name!r}"


@mcp.tool()
@agent_tool
def agent_restart() -> str:
    """Restart the in-VM agent (use when desktop tools hang but run/processes still answer). Takes ~5 s. When the
    agent does not answer at all, its Scheduled Task is started through the host instead."""
    get_client().rpc("restart")
    time.sleep(2)
    return f"agent restart requested; {_wait_agent(60)}"


@mcp.tool()
@agent_tool
def vm_screenshot_host(save_as: str | None = None, include_image: bool | None = None):
    """Screenshot taken by the hypervisor, works even when the in-VM agent is down (boot screens, frozen desktop). Saved on the Mac.
    include_image as in screenshot."""
    data = get_gate().screenshot_png()
    path = _save_png(data, save_as, prefix="host")
    return _with_image(f"saved {path}", base64.b64encode(data).decode(), include_image)


@mcp.tool()
@agent_tool
def vm_keys_host(keys: str) -> str:
    """Send keystrokes through the hypervisor when the agent is down. Space-separated QEMU key names, chords with '-':
    "ctrl-alt-delete", "ret", "esc", "f8", "a b c". For normal typing use type_text/keys instead."""
    get_gate().run("sendkey", *keys.split())
    return f"sent {keys}"


# ---- sharing the VM between sessions -------------------------------------------


@mcp.tool()
@agent_tool
def vm_lock(wait_s: int = 120, idle_minutes: int = DEFAULT_IDLE_MIN, purpose: str | None = None, steal: bool = False) -> str:
    """Take the VM for this session, or join the queue and wait up to wait_s seconds (0 = just queue, max 900) for it.
    VM tools take the lease by themselves when the VM is free; use this to wait for a busy VM, to set how long the
    lease survives without VM tool use (idle_minutes, 1..240, default 15: raise it before long builds between VM
    steps), or to label the session (purpose, shown to other sessions). Your queue place is kept while this session
    runs, so after a timeout call vm_lock again or vm_lock_status. steal=true takes the VM from its holder at once:
    only when the user says the holder is abandoned."""
    lease = get_lease()
    if not lease.enabled:
        return "lease disabled (WINBENCH_LEASE=off): this session may always use the VM"
    lease.idle_s = max(1, min(int(idle_minutes), MAX_IDLE_MIN)) * 60
    if purpose:
        lease.label = sanitize_label(f"{purpose}@{os.getpid()}")
    view, note = lease.wait_with_note(max(0, min(int(wait_s), 900)), steal=bool(steal))
    if view.get("you") == "holder":
        return "VM locked for this session.\n" + describe_view(view) + note
    return f"VM still busy after waiting {int(wait_s)} s; you keep your queue place.\n" + describe_view(view)


@mcp.tool()
@agent_tool
def vm_unlock() -> str:
    """Release the VM (or leave the queue) so the next session can use it. Do this when you are done testing. A later
    VM tool call takes the lease again if the VM is free."""
    lease = get_lease()
    if not lease.enabled:
        return "lease disabled (WINBENCH_LEASE=off)"
    if lease.role == "none":
        return "this session holds no lease and is not queued.\n" + describe_view(lease.status())
    return "released.\n" + describe_view(lease.release())


@mcp.tool()
@agent_tool
def vm_lock_status() -> str:
    """Who holds the VM, for how long and how idle, the queue, and this session's place. Also keeps a queued session's
    place alive (cheap, safe to poll every 30 s or so)."""
    lease = get_lease()
    if not lease.enabled:
        return "lease disabled (WINBENCH_LEASE=off)"
    return describe_view(lease.status())

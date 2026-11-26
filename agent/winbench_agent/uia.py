"""UI Automation: describe the screen as text, act on described elements.

Everything here runs on the desktop worker thread (COM STA). Windows only.
"""

import ctypes
import ctypes.wintypes
import logging
import sys
import time

from . import debug, inputs, procs, tree
from .elements import ElementMap, Node, StaleElement, identity_changed
from .treefmt import format_tree

log = logging.getLogger("winbench.uia")


class StoppedInDebugger(RuntimeError):
    """The window belongs to a process sitting at a cdb prompt: UI Automation on it would block for good."""


DESKTOP = None
ELEMENTS = ElementMap()


def init_desktop() -> None:
    sys.coinit_flags = 2  # COINIT_APARTMENTTHREADED, must be set before pywinauto imports comtypes
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:  # noqa: BLE001
        pass
    from pywinauto import Desktop

    global DESKTOP
    DESKTOP = Desktop(backend="uia")
    log.info("UIA desktop ready")


def _rect(info) -> tuple[int, int, int, int]:
    r = info.rectangle
    return (int(r.left), int(r.top), int(r.right), int(r.bottom))


_U32 = None


def _user32():
    """user32 with 64-bit-safe signatures for the handle functions used here (defaults truncate HWNDs to int)."""
    global _U32
    if _U32 is None:
        w = ctypes.wintypes
        u = ctypes.WinDLL("user32", use_last_error=True)
        for fn in ("IsWindow", "IsWindowVisible", "IsIconic"):
            getattr(u, fn).argtypes = [w.HWND]
            getattr(u, fn).restype = w.BOOL
        u.GetAncestor.argtypes = [w.HWND, w.UINT]
        u.GetAncestor.restype = w.HWND
        u.WindowFromPoint.argtypes = [w.POINT]
        u.WindowFromPoint.restype = w.HWND
        u.GetForegroundWindow.restype = w.HWND
        u.EnumWindows.argtypes = [_ENUM_PROC, w.LPARAM]
        u.EnumWindows.restype = w.BOOL
        u.GetWindowTextW.argtypes = [w.HWND, w.LPWSTR, ctypes.c_int]
        u.GetClassNameW.argtypes = [w.HWND, w.LPWSTR, ctypes.c_int]
        u.GetWindowThreadProcessId.argtypes = [w.HWND, ctypes.POINTER(w.DWORD)]
        u.GetWindowThreadProcessId.restype = w.DWORD
        u.GetWindowRect.argtypes = [w.HWND, ctypes.POINTER(w.RECT)]
        u.GetWindowRect.restype = w.BOOL
        u.IsZoomed.argtypes = [w.HWND]
        u.IsZoomed.restype = w.BOOL
        u.ShowWindow.argtypes = [w.HWND, ctypes.c_int]
        u.ShowWindow.restype = w.BOOL
        u.SetWindowPos.argtypes = [w.HWND, w.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, w.UINT]
        u.SetWindowPos.restype = w.BOOL
        u.SetForegroundWindow.argtypes = [w.HWND]
        u.SetForegroundWindow.restype = w.BOOL
        u.BringWindowToTop.argtypes = [w.HWND]
        u.BringWindowToTop.restype = w.BOOL
        u.AttachThreadInput.argtypes = [w.DWORD, w.DWORD, w.BOOL]
        u.AttachThreadInput.restype = w.BOOL
        u.AllowSetForegroundWindow.argtypes = [w.DWORD]
        u.AllowSetForegroundWindow.restype = w.BOOL
        _U32 = u
    return _U32


_ENUM_PROC = ctypes.WINFUNCTYPE(ctypes.wintypes.BOOL, ctypes.wintypes.HWND, ctypes.wintypes.LPARAM) if sys.platform == "win32" else None


def _window_pid(hwnd: int) -> int:
    pid = ctypes.wintypes.DWORD()
    _user32().GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


def _enum_top_windows() -> list[dict]:
    """Visible, titled top-level windows straight from user32. None of these calls sends a message to the window's
    own thread, so a frozen process (stopped under the debugger, hung) costs nothing here; UI Automation's
    enumeration waits on every such window and took 100 s with one present."""
    u = _user32()
    out: list[dict] = []

    def visit(hwnd, _lparam):
        if u.IsWindowVisible(hwnd):
            title = ctypes.create_unicode_buffer(512)
            u.GetWindowTextW(hwnd, title, 512)
            if title.value:
                cls = ctypes.create_unicode_buffer(256)
                u.GetClassNameW(hwnd, cls, 256)
                rc = ctypes.wintypes.RECT()
                u.GetWindowRect(hwnd, ctypes.byref(rc))
                out.append(
                    {
                        "hwnd": int(hwnd),
                        "title": title.value,
                        "class": cls.value,
                        "pid": _window_pid(int(hwnd)),
                        "rect": [int(rc.left), int(rc.top), int(rc.right), int(rc.bottom)],
                        "minimized": bool(u.IsIconic(hwnd)),
                    }
                )
        return True

    u.EnumWindows(_ENUM_PROC(visit), 0)
    return out


def _stopped_in(hwnd: int) -> tuple[int, str] | None:
    """(pid, session) when the window's process sits at a cdb prompt."""
    stopped = debug.stopped_pids()
    if not stopped:
        return None
    pid = _window_pid(hwnd)
    sid = stopped.get(pid)
    return (pid, sid) if sid else None


def _refuse_if_stopped(hwnd: int) -> None:
    hit = _stopped_in(hwnd)
    if hit:
        pid, sid = hit
        raise StoppedInDebugger(
            f"window 0x{hwnd:x} belongs to pid {pid}, which is stopped in debugger session {sid}; UI calls on it would "
            f"hang. Let it run first: dbg_cmd({sid}, 'g') (or dbg_close), then retry"
        )


def _root_hwnd(hwnd: int) -> int:
    GA_ROOT = 2
    return int(_user32().GetAncestor(hwnd, GA_ROOT) or hwnd)


def _stale_reason(node: Node) -> str | None:
    """None while the element is usable: its top-level window exists and is shown; it is visible with a non-empty
    rectangle; it is still the same control (type / automation id / identity name); nothing else covers its centre.
    Otherwise a short reason (logged), because a closed window can leave UIA elements that still answer is_visible()."""
    try:
        top = int(getattr(node, "top_hwnd", 0) or 0)
        u = _user32()
        if top and not u.IsWindow(top):
            return "window gone"
        if top and (not u.IsWindowVisible(top) or u.IsIconic(top)):
            return "window hidden or minimized"
        if top:
            hit = _stopped_in(top)
            if hit:
                return f"process {hit[0]} is stopped in debugger session {hit[1]}"
        ref = _ref(node)
        info = ref.element_info
        if not ref.is_visible():
            return "element not visible"
        l, t, r, b = _rect(info)
        if not (r > l and b > t and r > 0 and b > 0):
            return "element has no on-screen rectangle"
        live_type, live_name, live_id = info.control_type or "Unknown", info.name or "", info.automation_id or ""
        if identity_changed(node, live_type, live_name, live_id):
            return f"element changed identity ({live_type} {live_name!r} id={live_id!r})"
        if top:
            cx, cy = (l + r) // 2, (t + b) // 2
            under = u.WindowFromPoint(ctypes.wintypes.POINT(cx, cy))
            if under and _root_hwnd(int(under)) != top:
                return f"covered by another window (0x{_root_hwnd(int(under)):x})"
        return None
    except Exception as e:  # noqa: BLE001
        return f"{type(e).__name__}: {e}"


def _alive(node: Node) -> bool:
    reason = _stale_reason(node)
    if reason:
        log.info("element %s stale: %s", node.id, reason)
    return reason is None


# ---- windows -----------------------------------------------------------


def list_windows() -> list[dict]:
    """Visible top-level windows (Win32, never UI Automation: see _enum_top_windows). `stopped` names the debugger
    session whose debuggee owns the window, so the caller knows UI calls on it will be refused."""
    stopped = debug.stopped_pids()
    out = []
    for w in _enum_top_windows():
        w["visible"] = True
        w["stopped"] = stopped.get(w["pid"])
        out.append(w)
    return out


def fmt_window_line(w: dict) -> str:
    l, t, r, b = w["rect"]
    flag = " [minimized]" if w.get("minimized") else ""
    if w.get("stopped"):
        sid = w["stopped"]
        flag += f" [stopped in debugger {sid}: UI calls refused until dbg_cmd({sid}, 'g') or dbg_close]"
    return f"0x{w['hwnd']:x} {w['title']} [{w['pid']}] ({l},{t}) {r - l}x{b - t}{flag}"


def window_titles_by_pid() -> dict[int, list[str]]:
    out: dict[int, list[str]] = {}
    for w in list_windows():
        out.setdefault(w["pid"], []).append(w["title"])
    return out


def _wrap_handle(hwnd: int):
    _refuse_if_stopped(int(hwnd))
    return DESKTOP.window(handle=hwnd).wrapper_object()


def resolve_window(window):
    if isinstance(window, int) or (isinstance(window, str) and window.strip().isdigit()):
        return _wrap_handle(int(window))
    if isinstance(window, str) and window.strip().lower().startswith("0x"):
        return _wrap_handle(int(window, 16))
    needle = str(window).strip().lower()
    wins = list_windows()
    exact = [w for w in wins if w["title"].lower() == needle]
    partial = [w for w in wins if needle in w["title"].lower()]
    pick = (exact or partial or [None])[0]
    if pick is None:
        titles = ", ".join(repr(w["title"]) for w in wins[:15])
        raise LookupError(f"no window matching {window!r}; open windows: {titles}")
    return _wrap_handle(pick["hwnd"])


def _foreground():
    hwnd = _user32().GetForegroundWindow()
    if not hwnd:
        raise LookupError("no foreground window")
    return _wrap_handle(int(hwnd))


def _is_foreground(hwnd: int) -> bool:
    fg = int(_user32().GetForegroundWindow() or 0)
    return bool(fg) and _root_hwnd(fg) == _root_hwnd(hwnd)


def _force_foreground(hwnd: int) -> bool:
    """Windows refuses SetForegroundWindow to a process that is not in the foreground itself (the focus-stealing
    rule), so set_focus can silently leave another window on top. Attaching this thread's input queue to the current
    foreground window's thread lifts that restriction for the duration of the call."""
    u = _user32()
    k32 = ctypes.windll.kernel32
    SW_RESTORE, HWND_TOP, SWP_NOMOVE, SWP_NOSIZE = 9, 0, 0x2, 0x1
    if u.IsIconic(hwnd):
        u.ShowWindow(hwnd, SW_RESTORE)
    fg = int(u.GetForegroundWindow() or 0)
    me = int(k32.GetCurrentThreadId())
    tids = {int(u.GetWindowThreadProcessId(fg, None)) if fg else 0, int(u.GetWindowThreadProcessId(hwnd, None))} - {0, me}
    attached = [t for t in tids if u.AttachThreadInput(me, t, True)]
    try:
        u.AllowSetForegroundWindow(0xFFFFFFFF)  # ASFW_ANY
        u.BringWindowToTop(hwnd)
        u.SetWindowPos(hwnd, HWND_TOP, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE)
        u.SetForegroundWindow(hwnd)
    finally:
        for t in attached:
            u.AttachThreadInput(me, t, False)
    time.sleep(0.15)
    return _is_foreground(hwnd)


def _activate(w) -> str:
    """Bring a top-level window wrapper to the foreground: 'uia', 'forced', or 'failed'."""
    hwnd = int(w.handle)
    try:
        w.set_focus()
        time.sleep(0.15)
    except Exception as e:  # noqa: BLE001
        log.info("set_focus on 0x%x failed: %s", hwnd, e)
    if _is_foreground(hwnd):
        return "uia"
    return "forced" if _force_foreground(hwnd) else "failed"


def focus_window(window) -> dict:
    w = resolve_window(window)
    method = _activate(w)
    out = {"hwnd": int(w.handle), "title": w.window_text(), "method": method}
    if method == "failed":
        fg = int(_user32().GetForegroundWindow() or 0)
        out["foreground"] = f"0x{fg:x}"
    return out


def move_window(window, x: int | None = None, y: int | None = None, width: int | None = None,
                height: int | None = None, state: str | None = None) -> dict:  # fmt: skip
    """Move/resize a top-level window (screen pixels; omitted values keep the current ones) or change its state."""
    SW = {"maximize": 3, "minimize": 6, "restore": 9, "normal": 9}
    SWP_NOZORDER, SWP_NOACTIVATE = 0x4, 0x10
    if state is not None and state not in SW:
        raise ValueError(f"state must be one of {', '.join(SW)}")
    hwnd = int(resolve_window(window).handle)
    u = _user32()
    geometry = any(v is not None for v in (x, y, width, height))
    if geometry and state in ("maximize", "minimize"):
        raise ValueError("pass either a geometry or state=maximize/minimize, not both")
    if state is not None:
        u.ShowWindow(hwnd, SW[state])
    if geometry:
        if u.IsZoomed(hwnd) or u.IsIconic(hwnd):
            u.ShowWindow(hwnd, SW["restore"])
            time.sleep(0.2)
        rc = ctypes.wintypes.RECT()
        u.GetWindowRect(hwnd, ctypes.byref(rc))
        nx = rc.left if x is None else int(x)
        ny = rc.top if y is None else int(y)
        nw = rc.right - rc.left if width is None else int(width)
        nh = rc.bottom - rc.top if height is None else int(height)
        if nw <= 0 or nh <= 0:
            raise ValueError("width and height must be positive")
        if not u.SetWindowPos(hwnd, None, nx, ny, nw, nh, SWP_NOZORDER | SWP_NOACTIVATE):
            raise OSError(f"SetWindowPos failed (error {ctypes.get_last_error()})")
    time.sleep(0.25)
    rc = ctypes.wintypes.RECT()
    u.GetWindowRect(hwnd, ctypes.byref(rc))
    now = "minimized" if u.IsIconic(hwnd) else "maximized" if u.IsZoomed(hwnd) else "normal"
    return {"hwnd": hwnd, "rect": [rc.left, rc.top, rc.right, rc.bottom], "state": now}


def close_window(window) -> dict:
    w = resolve_window(window)
    title = w.window_text()
    w.close()
    return {"closed": title}


# ---- describe ----------------------------------------------------------


_CACHE = None  # (IUIA, cache request) for the current worker thread; rebuilt on a fresh thread


def _uia_cache():
    """One CacheRequest holding every property describe shows, so a node costs one cross-process call
    (FindAllBuildCache per parent) instead of a dozen."""
    global _CACHE
    import threading

    from pywinauto.uia_defines import IUIA

    tid = threading.get_ident()
    if _CACHE is not None and _CACHE[0] == tid:
        return _CACHE[1], _CACHE[2]
    ia = IUIA()
    m = ia.UIA_dll
    cr = ia.iuia.CreateCacheRequest()
    for name in PROP_NAMES.values():
        cr.AddProperty(getattr(m, f"UIA_{name}PropertyId"))
    cr.TreeScope = m.TreeScope_Element
    _CACHE = (tid, ia, cr)
    return ia, cr


# property dict key -> UIA property name (UIA_<name>PropertyId)
PROP_NAMES = {
    "ctype": "ControlType",
    "name": "Name",
    "auto_id": "AutomationId",
    "rect": "BoundingRectangle",
    "offscreen": "IsOffscreen",
    "enabled": "IsEnabled",
    "focused": "HasKeyboardFocus",
    "password": "IsPassword",
    "accel": "AcceleratorKey",
    "hwnd": "NativeWindowHandle",
    "p_invoke": "IsInvokePatternAvailable",
    "p_toggle": "IsTogglePatternAvailable",
    "p_expand": "IsExpandCollapsePatternAvailable",
    "p_select": "IsSelectionItemPatternAvailable",
    "p_value": "IsValuePatternAvailable",
    "p_range": "IsRangeValuePatternAvailable",
    "p_scroll": "IsScrollPatternAvailable",
    "p_scrollitem": "IsScrollItemPatternAvailable",
    "p_text": "IsTextPatternAvailable",
    "p_window": "IsWindowPatternAvailable",
    "toggle": "ToggleToggleState",
    "expand": "ExpandCollapseExpandCollapseState",
    "selected": "SelectionItemIsSelected",
    "value": "ValueValue",
    "readonly": "ValueIsReadOnly",
    "r_value": "RangeValueValue",
    "r_min": "RangeValueMinimum",
    "r_max": "RangeValueMaximum",
    "s_h": "ScrollHorizontalScrollPercent",
    "s_v": "ScrollVerticalScrollPercent",
    "s_hs": "ScrollHorizontallyScrollable",
    "s_vs": "ScrollVerticallyScrollable",
    "modal": "WindowIsModal",
}


def _plain(v):
    """A cached UIA value, or None for 'not supported' (a COM object) and anything else exotic."""
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    if isinstance(v, (tuple, list)) and all(isinstance(x, (int, float)) for x in v):
        return tuple(v)
    return None


def _element_props(el, ia, cached: bool = True) -> dict | None:
    get = el.GetCachedPropertyValue if cached else el.GetCurrentPropertyValue
    m = ia.UIA_dll
    raw = {}
    for key, name in PROP_NAMES.items():
        try:
            raw[key] = _plain(get(getattr(m, f"UIA_{name}PropertyId")))
        except Exception:  # noqa: BLE001
            raw[key] = None
    rect = raw.get("rect")
    if not rect or len(rect) != 4:
        return None
    left, top, w, h = (int(round(v)) for v in rect)  # the property is (left, top, width, height)
    ctype = ia.known_control_type_ids.get(raw.get("ctype"), "Unknown") if raw.get("ctype") is not None else "Unknown"
    pats = {k[2:] for k in raw if k.startswith("p_") and raw[k]}
    p = {
        "ctype": ctype,
        "name": raw.get("name") or "",
        "auto_id": raw.get("auto_id") or "",
        "rect": (left, top, left + w, top + h),
        "offscreen": bool(raw.get("offscreen")),
        "enabled": raw.get("enabled") is not False,
        "focused": bool(raw.get("focused")),
        "password": bool(raw.get("password")),
        "accel": raw.get("accel") or "",
        "patterns": pats,
        "toggle": raw.get("toggle") if "toggle" in pats else None,
        "expand": raw.get("expand") if "expand" in pats else None,
        "selected": raw.get("selected") if "select" in pats else None,
        "value": raw.get("value") if "value" in pats else None,
        "readonly": raw.get("readonly") if "value" in pats else None,
        "modal": bool(raw.get("modal")) if "window" in pats else False,
        "range": None,
        "scroll": None,
    }
    if "range" in pats and raw.get("r_min") is not None and raw.get("r_max") is not None:
        p["range"] = (raw.get("r_value"), raw["r_min"], raw["r_max"])
    if "scroll" in pats:
        p["scroll"] = (raw.get("s_h") or 0, raw.get("s_v") or 0, bool(raw.get("s_hs")), bool(raw.get("s_vs")))
    return p


def _text_of(el) -> str | None:
    try:
        from pywinauto.uia_defines import get_elem_interface

        return str(get_elem_interface(el, "Text").DocumentRange.GetText(200))
    except Exception:  # noqa: BLE001
        return None


def _walk(root, max_depth: int, max_nodes: int, elements: ElementMap, interactive_only: bool = False) -> tree.Walk:
    try:
        top_hwnd = int(root.handle or 0)
    except Exception:  # noqa: BLE001
        top_hwnd = 0
    ia, cr = _uia_cache()
    m = ia.UIA_dll
    true_cond = ia.true_condition
    root_el = root.element_info.element.BuildUpdatedCache(cr)

    def children(el):
        arr = el.FindAllBuildCache(m.TreeScope_Children, true_cond, cr)
        return [arr.GetElement(i) for i in range(arr.Length)] if arr else []

    return tree.build(
        root_el,
        children,
        lambda el: _element_props(el, ia),
        elements,
        max_depth=max_depth,
        max_nodes=max_nodes,
        interactive_only=interactive_only,
        top_hwnd=top_hwnd,
        text_fallback=_text_of,
    )


def _ref(node: Node):
    """The pywinauto wrapper for a node, built on first use (the walk itself only keeps raw elements)."""
    if node.ref is None and node.elem is not None:
        from pywinauto.controls.uiawrapper import UIAWrapper
        from pywinauto.uia_element_info import UIAElementInfo

        node.ref = UIAWrapper(UIAElementInfo(node.elem))
    return node.ref


def describe(window=None, max_depth: int = 10, max_nodes: int = 300, interactive_only: bool = False) -> str:
    global ELEMENTS
    fresh = ElementMap()  # filled locally; swapped in only when the walk completes, so a timed-out walk leaves no ids
    wins = list_windows()
    lines = ["Windows:"]
    for w in wins:
        lines.append("  " + fmt_window_line(w))
    root = resolve_window(window) if window else _foreground()
    title = root.window_text()
    walk = _walk(root, max_depth, max_nodes, fresh, interactive_only=bool(interactive_only))
    ELEMENTS = fresh
    lines.append("")
    kind = "Interactive elements" if interactive_only else "Tree"
    lines.append(f'{kind} of "{title}" (hwnd 0x{int(root.handle):x}):')
    if walk.modal is not None:
        lines.append(f'(modal dialog "{walk.modal}" is open: only its elements are listed)')
    lines.append(format_tree(walk.nodes, max_nodes) if walk.nodes else "(no elements)")
    if walk.truncated:
        lines.append(f"... cut at max_nodes={max_nodes} (raise max_nodes, lower max_depth, pass window= or interactive_only=true)")
    return "\n".join(lines)


# ---- actions on elements ----------------------------------------------


def _bring_to_front(top: int) -> None:
    """Raise the element's window before acting, like a person would; an unrelated window on top is then no longer
    an obstacle, while a modal dialog owned by the same app stays above it and is still detected as cover."""
    u = _user32()
    fg = int(u.GetForegroundWindow() or 0)
    if not top or (fg and _root_hwnd(fg) == top):
        return
    try:
        _activate(_wrap_handle(top))
    except Exception as e:  # noqa: BLE001
        log.info("could not raise window 0x%x: %s", top, e)


def _node(element: str) -> Node:
    node = ELEMENTS.get(str(element))
    _bring_to_front(int(getattr(node, "top_hwnd", 0) or 0))
    return ELEMENTS.get(str(element), alive=_alive)


def ui_click(element: str, button: str = "left", double: bool = False) -> dict:
    node = _node(element)
    ref = _ref(node)
    try:
        l, t, r, b = _rect(ref.element_info)  # live rectangle, never the one from describe time
    except Exception:  # noqa: BLE001
        raise StaleElement(f"element {node.id} is stale; call screen_describe again") from None
    cx, cy = (l + r) // 2, (t + b) // 2
    try:
        ref.click_input(button=button, double=bool(double))
    except Exception as e:  # noqa: BLE001
        raise StaleElement(f"element {node.id} could not be clicked ({type(e).__name__}); call screen_describe again") from None
    return {"clicked": node.id, "name": node.name, "at": [cx, cy]}


def ui_invoke(element: str) -> dict:
    node = _node(element)
    ref = _ref(node)
    for method in ("invoke", "toggle", "expand", "select"):
        fn = getattr(ref, method, None)
        if fn is None:
            continue
        try:
            fn()
            return {"element": node.id, "pattern": method}
        except Exception:  # noqa: BLE001
            continue
    raise RuntimeError(f"{node.id} supports none of Invoke/Toggle/Expand/Select; use ui_click")


def ui_set_value(element: str, text: str) -> dict:
    node = _node(element)
    ref = _ref(node)
    try:
        ref.iface_value.SetValue(str(text))
        return {"element": node.id, "method": "value-pattern"}
    except Exception:  # noqa: BLE001
        pass
    ref.click_input()
    time.sleep(0.1)
    inputs.press("ctrl+a")
    inputs.type_text(str(text))
    return {"element": node.id, "method": "typed"}


SCROLL_AMOUNT = {("page", -1): 0, ("line", -1): 1, ("page", 1): 3, ("line", 1): 4}  # UIA ScrollAmount
NO_AMOUNT = 2
NO_SCROLL = -1.0


def _scroll_target(el, ia, horizontal: bool, max_up: int = 12):
    """The element itself or its nearest ancestor that can scroll along the axis, with its Scroll pattern."""
    from pywinauto.uia_defines import get_elem_interface

    walker = ia.iuia.ControlViewWalker
    cur = el
    for _ in range(max_up):
        if cur is None:
            break
        try:
            pat = get_elem_interface(cur, "Scroll")
            if (pat.CurrentHorizontallyScrollable if horizontal else pat.CurrentVerticallyScrollable):
                return cur, pat
        except Exception:  # noqa: BLE001 - no Scroll pattern here
            pass
        try:
            cur = walker.GetParentElement(cur)
        except Exception:  # noqa: BLE001
            break
    return None, None


def ui_scroll(element: str, direction: str = "down", amount: str = "page", count: int = 1, percent: float | None = None) -> dict:
    """Scroll the element's scrollable area (the element or its nearest scrollable ancestor) through UIA's Scroll
    pattern; direction=into_view scrolls the element itself into view (ScrollItem pattern)."""
    from pywinauto.uia_defines import IUIA, get_elem_interface

    direction, amount = direction.lower(), amount.lower()
    if direction not in ("up", "down", "left", "right", "into_view"):
        raise ValueError("direction must be up, down, left, right or into_view")
    if amount not in ("page", "line"):
        raise ValueError("amount must be page or line")
    node = _node(element)
    el = node.elem if node.elem is not None else _ref(node).element_info.element
    if direction == "into_view":
        try:
            get_elem_interface(el, "ScrollItem").ScrollIntoView()
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(f"{node.id} cannot be scrolled into view (no ScrollItem pattern: {type(e).__name__})") from None
        return {"element": node.id, "method": "scroll-into-view"}
    ia = IUIA()
    horizontal = direction in ("left", "right")
    target, pat = _scroll_target(el, ia, horizontal)
    if pat is None:
        if horizontal:
            raise RuntimeError(f"no horizontally scrollable area at or above {node.id}; try keys('shift+...') or mouse")
        l, t, r, b = node.rect
        notches = max(1, int(count)) * (3 if amount == "page" else 1)
        inputs.mouse("scroll", (l + r) // 2, (t + b) // 2, delta=notches if direction == "up" else -notches)
        return {"element": node.id, "method": "mouse-wheel", "notches": notches}
    if percent is not None:
        p = max(0.0, min(100.0, float(percent)))
        pat.SetScrollPercent(p if horizontal else NO_SCROLL, NO_SCROLL if horizontal else p)
    else:
        step = SCROLL_AMOUNT[(amount, -1 if direction in ("up", "left") else 1)]
        for _ in range(max(1, min(int(count), 100))):
            pat.Scroll(step if horizontal else NO_AMOUNT, NO_AMOUNT if horizontal else step)
    time.sleep(0.1)
    try:
        name = target.CurrentName or ""
    except Exception:  # noqa: BLE001
        name = ""
    return {
        "element": node.id,
        "method": "scroll-pattern",
        "area": name,
        "v_percent": round(float(pat.CurrentVerticalScrollPercent), 1),
        "h_percent": round(float(pat.CurrentHorizontalScrollPercent), 1),
    }


def annotation_boxes(max_cover: float = 0.6) -> list[tuple[str, tuple[int, int, int, int]]]:
    """(id, rect) of the elements of the last screen_describe, minus huge ones (whole windows, panes) that would
    only bury the rest under their frames."""
    u = ctypes.windll.user32
    sw, sh = u.GetSystemMetrics(0), u.GetSystemMetrics(1)
    out = []
    for n in ELEMENTS.nodes():
        w, h = n.size
        if w * h > max_cover * sw * sh:
            continue
        out.append((n.id, n.rect))
    return out


# ---- waiting -----------------------------------------------------------


def _shallow_names(root, levels: int = 2) -> list[str]:
    names: list[str] = []

    def visit(w, depth):
        try:
            n = w.element_info.name
        except Exception:  # noqa: BLE001
            return
        if n:
            names.append(n)
        if depth >= levels:
            return
        try:
            for c in w.children():
                visit(c, depth + 1)
        except Exception:  # noqa: BLE001
            return

    visit(root, 0)
    return names


def wait_for(text: str | None = None, window: str | None = None, gone: bool = False, timeout: float = 30) -> dict:
    if not text and not window:
        raise ValueError("wait_for needs text and/or window")
    t0 = time.monotonic()
    deadline = t0 + float(timeout)
    needle_t = (text or "").lower()
    needle_w = (window or "").lower()
    while True:
        match = None
        wins = list_windows()
        win_hits = [w for w in wins if needle_w in w["title"].lower()] if window else wins
        if window and not text:
            match = win_hits[0]["title"] if win_hits else None
        else:
            for w in win_hits:
                if needle_t in w["title"].lower():
                    match = w["title"]
                    break
                try:
                    names = _shallow_names(_wrap_handle(w["hwnd"]))
                except Exception:  # noqa: BLE001
                    names = []
                hit = next((n for n in names if needle_t in n.lower()), None)
                if hit:
                    match = hit
                    break
        present = match is not None
        if present != bool(gone):
            return {"found": True, "elapsed_s": round(time.monotonic() - t0, 1), "match": match}
        if time.monotonic() >= deadline:
            return {"found": False, "elapsed_s": round(time.monotonic() - t0, 1), "match": match}
        time.sleep(0.5)

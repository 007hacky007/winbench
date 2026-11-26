"""Build the screen_describe node list from UI Automation properties (pure: runs on any OS).

uia.py fetches each element's properties in one cached round trip and hands them over as a plain dict (see PROPS);
everything about which elements are shown, how they are numbered and which states they carry lives here.
"""

from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

from .elements import ElementMap, Node

CONTAINER_TYPES = {"Pane", "Group", "Custom"}
VALUE_TYPES = {"Edit", "ComboBox", "Slider", "ProgressBar", "Spinner", "Document", "Text"}
INTERACTIVE_TYPES = {
    "Button", "CheckBox", "RadioButton", "ComboBox", "Edit", "Hyperlink", "ListItem", "MenuItem", "TabItem",
    "TreeItem", "DataItem", "HeaderItem", "Slider", "Spinner", "SplitButton", "Document",
}  # fmt: skip
ACTION_PATTERNS = {"invoke", "toggle", "expand", "select"}
TOGGLE_STATES = {0: "unchecked", 1: "checked", 2: "mixed"}
EXPAND_STATES = {0: "collapsed", 1: "expanded", 2: "partly expanded"}  # 3 = leaf node: no state worth showing
MAX_VISIT = 5000  # elements looked at per walk, shown or not (interactive_only can skip a lot of them)

# Keys of the property dict uia.py produces for each element:
#   ctype, name, auto_id: str; rect: (l, t, r, b); offscreen, enabled, focused, password, modal: bool;
#   accel: str; patterns: set of invoke|toggle|expand|select|value|range|scroll|scrollitem|text|window;
#   toggle, expand: int | None; selected, readonly: bool | None; value: str | None;
#   range: (value, min, max) | None; scroll: (h_percent, v_percent, h_scrollable, v_scrollable) | None


@dataclass
class Walk:
    nodes: list[Node] = field(default_factory=list)
    truncated: bool = False
    modal: str | None = None  # name of the modal dialog the interactive view was narrowed to


def is_scrollable(p: dict) -> bool:
    s = p.get("scroll")
    return bool(s and (s[2] or s[3]))


# types that expose a writable Value pattern without being something you type into (web content, title bars)
NOT_EDITABLE_TYPES = {"Pane", "Group", "TitleBar", "Window", "Text", "Image", "StatusBar", "ToolBar", "Document"}


def is_interactive(p: dict) -> bool:
    pats = p.get("patterns") or set()
    ctype = p.get("ctype")
    if ctype == "Document":
        return p.get("readonly") is not True  # an editor, not a read-only web page or viewer
    if ctype in INTERACTIVE_TYPES or pats & ACTION_PATTERNS or "range" in pats:
        return True
    return "value" in pats and p.get("readonly") is False and ctype not in NOT_EDITABLE_TYPES


def states(p: dict) -> tuple[str, ...]:
    out: list[str] = []
    if p.get("toggle") in TOGGLE_STATES:
        out.append(TOGGLE_STATES[p["toggle"]])
    if p.get("expand") in EXPAND_STATES:
        out.append(EXPAND_STATES[p["expand"]])
    if p.get("selected"):
        out.append("selected")
    if p.get("password"):
        out.append("password")
    if p.get("readonly") and p.get("ctype") in ("Edit", "ComboBox", "Document"):
        out.append("readonly")
    r = p.get("range")
    if r is not None:
        out.append(f"range={_num(r[1])}..{_num(r[2])}")
    if is_scrollable(p):
        h, v, hs, vs = p["scroll"]
        parts = ([f"v={_num(v)}%"] if vs else []) + ([f"h={_num(h)}%"] if hs else [])
        out.append("scroll " + " ".join(parts))
    if p.get("modal"):
        out.append("modal")
    if p.get("accel"):
        out.append(f"key={p['accel']}")
    return tuple(out)


def _num(v: Any) -> str:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return str(v)
    return str(int(f)) if f == int(f) else f"{f:.1f}"


def node_value(p: dict, fallback: Callable[[], str | None] | None = None) -> str | None:
    if p.get("password"):
        return None
    r = p.get("range")
    if r is not None and p.get("ctype") in ("Slider", "ProgressBar", "Spinner", "ScrollBar") and p.get("value") in (None, ""):
        return _num(r[0])
    if p.get("ctype") not in VALUE_TYPES:
        return None
    if p.get("value") is not None:
        return str(p["value"])
    return fallback() if fallback is not None and p.get("ctype") in ("Document", "Edit") else None


def build(
    root: Any,
    children: Callable[[Any], Iterable[Any]],
    props: Callable[[Any], dict | None],
    elements: ElementMap,
    *,
    max_depth: int = 10,
    max_nodes: int = 300,
    interactive_only: bool = False,
    top_hwnd: int = 0,
    text_fallback: Callable[[Any], str | None] | None = None,
) -> Walk:
    """Depth-first walk. Full mode: every visible element, unnamed containers folded into their children (as before).
    interactive_only: a flat list of controls you can act on plus scrollable areas; when a modal dialog is inside
    the tree, only its elements (what a user can reach while it is open)."""
    walk = Walk()
    counter = [0]
    visited = [0]
    modal_ranges: list[tuple[int, int, str]] = []

    def visit(el: Any, depth: int, ctx: str) -> None:
        if walk.truncated:
            return
        visited[0] += 1
        if visited[0] > MAX_VISIT:
            walk.truncated = True
            return
        p = props(el)
        if not p:
            return
        l, t, r, b = p["rect"]
        if p.get("offscreen") or r <= l or b <= t:
            return
        ctype = p.get("ctype") or "Unknown"
        name, auto_id = p.get("name") or "", p.get("auto_id") or ""
        if interactive_only:
            show = depth > 0 and (is_interactive(p) or is_scrollable(p))
        else:
            show = not (ctype in CONTAINER_TYPES and not name and not auto_id and depth > 0)
        modal_here = bool(p.get("modal")) and depth > 0
        start = len(walk.nodes)
        next_depth = depth
        if show:
            if len(walk.nodes) >= max_nodes:
                walk.truncated = True
                return
            counter[0] += 1
            node = Node(
                id=f"e{counter[0]}",
                depth=0 if interactive_only else depth,
                ctype=ctype,
                name=name,
                auto_id=auto_id,
                rect=(l, t, r, b),
                value=node_value(p, (lambda: text_fallback(el)) if text_fallback else None),
                focused=bool(p.get("focused")),
                enabled=p.get("enabled") is not False,
                states=states(p),
                context=ctx if interactive_only else "",
                elem=el,
            )
            node.top_hwnd = top_hwnd  # type: ignore[attr-defined]
            walk.nodes.append(node)
            elements.add(node)
            next_depth = depth + 1
        if not interactive_only and next_depth > max_depth:
            return
        if interactive_only and depth >= max_depth + 10:  # flat view: depth only bounds runaway trees
            return
        child_ctx = ctx
        if depth > 0 and name and ctype not in INTERACTIVE_TYPES:
            child_ctx = name
        try:
            kids = list(children(el))
        except Exception:  # noqa: BLE001 - element vanished mid-walk
            kids = []
        for kid in kids:
            visit(kid, next_depth if not interactive_only else depth + 1, child_ctx)
        if modal_here:
            modal_ranges.append((start, len(walk.nodes), name))

    visit(root, 0, "")
    if interactive_only and modal_ranges:
        start, end, name = modal_ranges[-1]
        keep = walk.nodes[start:end]
        if keep:
            walk.nodes = keep
            walk.modal = name
    return walk

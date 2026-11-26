"""Compact text rendering of a UI tree for a text-only model."""

from .elements import Node

MAX_TEXT = 80


def _clip(s: str) -> str:
    s = s.replace("\r\n", "\n").replace("\n", "\\n").replace("\r", "\\n")
    if len(s) > MAX_TEXT:
        return s[:MAX_TEXT] + "..."
    return s


def format_node(n: Node) -> str:
    cx, cy = n.center
    w, h = n.size
    parts = [n.id, f'{n.ctype} "{_clip(n.name)}"']
    if n.context:
        parts.append(f'in "{_clip(n.context)}"')
    if n.auto_id:
        parts.append(f"id={_clip(n.auto_id)}")
    parts.append(f"({cx},{cy}) {w}x{h}")
    if n.value is not None:
        parts.append(f'value="{_clip(n.value)}"')
    parts.extend(n.states)
    if n.focused:
        parts.append("focused")
    if not n.enabled:
        parts.append("disabled")
    return " " * n.depth + " | ".join(parts)


def format_tree(nodes: list[Node], max_nodes: int) -> str:
    lines = [format_node(n) for n in nodes[:max_nodes]]
    omitted = len(nodes) - len(lines)
    if omitted > 0:
        lines.append(f"... {omitted} more elements omitted (raise max_nodes or pass window=)")
    return "\n".join(lines)

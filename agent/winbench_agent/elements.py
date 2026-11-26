"""Element ids handed to the model by screen_describe, and the map behind them."""

from dataclasses import dataclass, field
from typing import Any, Callable


class StaleElement(Exception):
    pass


class UnknownElement(Exception):
    pass


@dataclass
class Node:
    id: str
    depth: int
    ctype: str
    name: str
    auto_id: str
    rect: tuple[int, int, int, int]  # left, top, right, bottom
    value: str | None
    focused: bool
    enabled: bool
    ref: Any = None  # the live UIA wrapper, when there is one (built on demand from elem)
    states: tuple = field(default=())  # checked, expanded, selected, scroll v=40%, ... (tree.states)
    context: str = ""  # nearest named ancestor, shown in the flat interactive view
    elem: Any = None  # the raw IUIAutomationElement the walk found

    @property
    def center(self) -> tuple[int, int]:
        l, t, r, b = self.rect
        return ((l + r) // 2, (t + b) // 2)

    @property
    def size(self) -> tuple[int, int]:
        l, t, r, b = self.rect
        return (r - l, b - t)


# control types whose name legitimately changes while the element stays the same (titles, text content)
FLOATING_NAME_TYPES = {"Window", "Pane", "Document", "Edit", "Text", "ComboBox", "StatusBar", "TitleBar", "Group"}


def identity_changed(node: Node, ctype: str, name: str, auto_id: str) -> bool:
    """True when the live element behind a described id is no longer the same control
    (re-rendered list, recycled container): type or automation id differ, or the name differs
    for a control type whose name is its identity."""
    if ctype != node.ctype or (auto_id or "") != (node.auto_id or ""):
        return True
    if node.ctype in FLOATING_NAME_TYPES:
        return False
    return (name or "") != (node.name or "")


class ElementMap:
    def __init__(self) -> None:
        self._nodes: dict[str, Node] = {}

    def reset(self) -> None:
        self._nodes.clear()

    def add(self, node: Node) -> None:
        self._nodes[node.id] = node

    def get(self, element_id: str, alive: Callable[[Node], bool] | None = None) -> Node:
        node = self._nodes.get(element_id)
        if node is None:
            raise UnknownElement(f"unknown element {element_id}; call screen_describe first")
        if alive is not None and not alive(node):
            raise StaleElement(f"element {element_id} is stale; call screen_describe again")
        return node

    def __len__(self) -> int:
        return len(self._nodes)

    def nodes(self) -> list[Node]:
        return list(self._nodes.values())

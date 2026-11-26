import pytest

from winbench_agent.elements import ElementMap, Node, StaleElement, UnknownElement


def node(eid, rect=(0, 0, 10, 10), name="n"):
    return Node(eid, 0, "Button", name, "", rect, None, False, True)


def test_get_unknown():
    with pytest.raises(UnknownElement, match="screen_describe"):
        ElementMap().get("e9")


def test_stale_element_raises():
    m = ElementMap()
    m.add(node("e1"))
    with pytest.raises(StaleElement, match="stale"):
        m.get("e1", alive=lambda n: False)


def test_get_alive_returns_node():
    m = ElementMap()
    n = node("e1")
    m.add(n)
    assert m.get("e1", alive=lambda n: True) is n
    assert m.get("e1") is n


def test_reset_clears():
    m = ElementMap()
    m.add(node("e1"))
    m.reset()
    assert len(m) == 0


def test_center():
    assert node("e1", rect=(10, 20, 110, 60)).center == (60, 40)


def test_identity_changed_detects_rerendered_items():
    from winbench_agent.elements import identity_changed

    n = Node("e3", 1, "ListItem", "Report.pdf", "", (0, 0, 10, 10), None, False, True)
    assert identity_changed(n, "ListItem", "Other.pdf", "") is True
    assert identity_changed(n, "Button", "Report.pdf", "") is True
    assert identity_changed(n, "ListItem", "Report.pdf", "") is False


def test_identity_changed_tolerates_floating_names():
    from winbench_agent.elements import identity_changed

    w = Node("e1", 0, "Window", "Untitled - Notepad", "", (0, 0, 10, 10), None, False, True)
    assert identity_changed(w, "Window", "*Untitled - Notepad", "") is False
    e = Node("e2", 1, "Edit", "Search", "txtSearch", (0, 0, 10, 10), "", True, True)
    assert identity_changed(e, "Edit", "Search", "txtOther") is True

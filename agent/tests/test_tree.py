"""tree.build over a fake UI tree (no Windows needed)."""

from winbench_agent import tree
from winbench_agent.elements import ElementMap
from winbench_agent.treefmt import format_tree


def el(ctype, name="", kids=(), rect=(0, 0, 100, 20), **p):
    return {"ctype": ctype, "name": name, "rect": rect, "kids": list(kids), **p}


def walk(root, **kw):
    m = ElementMap()
    w = tree.build(root, lambda e: e["kids"], lambda e: e, m, **kw)
    return w, m


APP = el(
    "Window",
    "Editor",
    kids=[
        el("Pane", kids=[  # unnamed container: folded in full mode
            el("CheckBox", "Wrap", patterns={"toggle"}, toggle=1),
            el("TreeItem", "src", patterns={"expand", "select"}, expand=0, selected=True),
            el("Edit", "Password", password=True, value="hunter2", patterns={"value"}, readonly=False),
            el("Text", "Status: ready"),
        ]),
        el("List", "Files", patterns={"scroll"}, scroll=(0, 40.0, False, True), kids=[
            el("ListItem", "a.txt", patterns={"select"}),
            el("ListItem", "far away", offscreen=True),
        ]),
        el("Slider", "Zoom", patterns={"range"}, range=(50.0, 10.0, 200.0)),
        el("Button", "Save", enabled=False, accel="Ctrl+S", patterns={"invoke"}),
    ],
)


def test_full_tree_shows_states_and_folds_unnamed_containers():
    w, _ = walk(APP)
    text = format_tree(w.nodes, 300)
    assert 'CheckBox "Wrap"' in text and "| checked" in text
    assert "collapsed | selected" in text
    assert "password" in text and "hunter2" not in text
    assert 'List "Files"' in text and "scroll v=40%" in text
    assert "range=10..200" in text and 'value="50"' in text
    assert "key=Ctrl+S" in text and "disabled" in text
    assert "Pane" not in text and "far away" not in text


def test_interactive_only_is_flat_and_drops_plain_text():
    w, m = walk(APP, interactive_only=True)
    names = [n.name for n in w.nodes]
    assert names == ["Wrap", "src", "Password", "Files", "a.txt", "Zoom", "Save"]
    assert all(n.depth == 0 for n in w.nodes)
    assert [n.id for n in w.nodes] == [f"e{i}" for i in range(1, 8)]
    assert len(m) == 7
    item = next(n for n in w.nodes if n.name == "a.txt")
    assert item.context == "Files"
    assert 'in "Files"' in format_tree([item], 10)


def test_interactive_only_narrows_to_an_open_modal_dialog():
    dlg = el("Window", "Save changes?", modal=True, kids=[el("Button", "Yes"), el("Button", "No")])
    root = el("Window", "Editor", kids=[el("Button", "Save"), dlg])
    w, _ = walk(root, interactive_only=True)
    assert [n.name for n in w.nodes] == ["Yes", "No"]
    assert w.modal == "Save changes?"


def test_full_mode_marks_a_modal_dialog():
    dlg = el("Window", "Save changes?", modal=True, kids=[el("Button", "Yes")])
    w, _ = walk(el("Window", "Editor", kids=[dlg]))
    assert "modal" in w.nodes[1].states and w.modal is None


def test_max_nodes_truncates():
    root = el("Window", "W", kids=[el("Button", f"b{i}") for i in range(10)])
    w, _ = walk(root, max_nodes=4)
    assert w.truncated and len(w.nodes) == 4


def test_vanished_children_are_skipped():
    def kids(e):
        if e["name"] == "boom":
            raise RuntimeError("element gone")
        return e["kids"]

    root = el("Window", "W", kids=[el("Group", "boom"), el("Button", "ok")])
    w = tree.build(root, kids, lambda e: e, ElementMap())
    assert [n.name for n in w.nodes] == ["W", "boom", "ok"]


def test_text_fallback_only_for_documents_without_a_value():
    root = el("Window", "W", kids=[el("Document", "doc"), el("Button", "b")])
    w = tree.build(root, lambda e: e["kids"], lambda e: e, ElementMap(), text_fallback=lambda e: "body text")
    assert [n.value for n in w.nodes] == [None, "body text", None]


def test_writable_value_on_containers_and_read_only_documents_is_not_interactive():
    assert not tree.is_interactive({"ctype": "Group", "patterns": {"value"}, "readonly": False})
    assert not tree.is_interactive({"ctype": "TitleBar", "patterns": {"value"}, "readonly": False})
    assert not tree.is_interactive({"ctype": "Document", "patterns": {"value"}, "readonly": True})
    assert tree.is_interactive({"ctype": "Document", "patterns": {"value", "text"}, "readonly": False})
    assert tree.is_interactive({"ctype": "Custom", "patterns": {"value"}, "readonly": False})

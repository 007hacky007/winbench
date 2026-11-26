from winbench_agent.elements import Node
from winbench_agent.treefmt import format_tree


def node(eid, name="n", depth=0):
    return Node(eid, depth, "Button", name, "", (0, 0, 10, 10), None, False, True)


def test_format_line_full():
    n = Node("e7", 2, "Edit", "Password", "txtPassword", (640, 400, 940, 424), "", True, True)
    assert format_tree([n], 300) == '  e7 | Edit "Password" | id=txtPassword | (790,412) 300x24 | value="" | focused'


def test_format_omits_empty_segments_and_marks_disabled():
    n = Node("e1", 0, "Button", "OK", "", (0, 0, 10, 10), None, False, False)
    assert format_tree([n], 300) == 'e1 | Button "OK" | (5,5) 10x10 | disabled'


def test_format_truncates_nodes():
    out = format_tree([node(f"e{i}") for i in range(10)], 3)
    assert out.count("\n") == 3
    assert out.endswith("... 7 more elements omitted (raise max_nodes or pass window=)")


def test_format_truncates_long_name():
    out = format_tree([node("e1", name="x" * 200)], 10)
    assert '"' + "x" * 80 + '..."' in out


def test_format_escapes_newlines_in_value():
    n = Node("e1", 0, "Document", "Text Editor", "", (0, 0, 10, 10), "line1\nline2", False, True)
    assert 'value="line1\\nline2"' in format_tree([n], 10)

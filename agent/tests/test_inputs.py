import pytest

from winbench_agent.inputs import VK_RETURN, VK_TAB, combo_to_pywinauto, effective_mode, escape_text, text_to_events


@pytest.mark.parametrize(
    "combo,exp",
    [
        ("ctrl+s", "^s"),
        ("alt+f4", "%{F4}"),
        ("enter", "{ENTER}"),
        ("ctrl+shift+esc", "^+{ESC}"),
        ("CTRL+Shift+S", "^+s"),
        ("f5", "{F5}"),
        ("ctrl+plus", "^{+}"),
        ("ctrl+a", "^a"),
        ("win+r", "{VK_LWIN down}r{VK_LWIN up}"),
        ("ctrl+alt+delete", "^%{DELETE}"),
        ("pgdn", "{PGDN}"),
        ("ctrl+1", "^1"),
        ("shift+tab", "+{TAB}"),
    ],
)
def test_combo(combo, exp):
    assert combo_to_pywinauto(combo) == exp


@pytest.mark.parametrize("combo", ["ctrl+banana", "", "ctrl+", "ctrl+shift"])
def test_combo_unknown(combo):
    with pytest.raises(ValueError):
        combo_to_pywinauto(combo)


def test_text_to_events_unicode_and_specials_verbatim():
    text = "Příliš žluťoučký kůň +^%~(){}"
    events = text_to_events(text)
    assert [kind for kind, _ in events] == ["unicode"] * len(text)
    assert "".join(v for _, v in events) == text


def test_text_to_events_newline_tab_and_astral():
    assert text_to_events("a\r\nb\tc") == [("unicode", "a"), ("vk", VK_RETURN), ("unicode", "b"), ("vk", VK_TAB), ("unicode", "c")]
    # characters outside the BMP are sent as a surrogate pair, one event per code unit
    assert text_to_events("\U0001F600") == [("unicode", "\ud83d"), ("unicode", "\ude00")]


@pytest.mark.parametrize(
    "text,mode,exp",
    [
        ("Příliš žluťoučký kůň", "auto", "paste"),  # multi-character text: exact via clipboard
        ("a", "auto", "keys"),  # a single character is a keystroke
        ("\n", "auto", "keys"),  # control characters alone are keystrokes
        ("x\ty", "auto", "paste"),
        ("hello", "keys", "keys"),
        ("h", "paste", "paste"),
    ],
)
def test_effective_mode(text, mode, exp):
    assert effective_mode(text, mode) == exp


def test_effective_mode_rejects_unknown():
    with pytest.raises(ValueError):
        effective_mode("x", "banana")


def test_escape_text_specials():
    assert escape_text("a+b^c%d~e(f){g}") == "a{+}b{^}c{%}d{~}e{(}f{)}{{}g{}}"
    assert escape_text("Příliš žluťoučký kůň") == "Příliš žluťoučký kůň"
    assert escape_text("x\ny") == "x{ENTER}y"
    assert escape_text("x\r\ny") == "x{ENTER}y"
    assert escape_text("a\tb") == "a{TAB}b"

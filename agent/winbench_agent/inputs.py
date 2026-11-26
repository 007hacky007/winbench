"""Keyboard and mouse input.

combo_to_pywinauto / escape_text are pure and unit-tested on any OS; press,
type_text and mouse import pywinauto lazily and only work on Windows.
"""

MODIFIERS = {"ctrl": "^", "control": "^", "shift": "+", "alt": "%"}
WIN_NAMES = {"win", "super", "meta", "lwin"}

NAMED_KEYS = {
    "enter": "ENTER",
    "return": "ENTER",
    "esc": "ESC",
    "escape": "ESC",
    "tab": "TAB",
    "space": "SPACE",
    "backspace": "BACKSPACE",
    "bs": "BACKSPACE",
    "delete": "DELETE",
    "del": "DELETE",
    "insert": "INSERT",
    "ins": "INSERT",
    "home": "HOME",
    "end": "END",
    "pgup": "PGUP",
    "pageup": "PGUP",
    "pgdn": "PGDN",
    "pagedown": "PGDN",
    "up": "UP",
    "down": "DOWN",
    "left": "LEFT",
    "right": "RIGHT",
    "prtsc": "PRTSC",
    "printscreen": "PRTSC",
    "capslock": "CAPSLOCK",
    "numlock": "NUMLOCK",
    "scrolllock": "SCROLLLOCK",
    "pause": "BREAK",
    "apps": "VK_APPS",
    "menu": "VK_APPS",
    "plus": "+",
    "minus": "-",
}
for _i in range(1, 25):
    NAMED_KEYS[f"f{_i}"] = f"F{_i}"

SPECIALS = set("+^%~(){}")


def _key_token(name: str) -> str:
    if name in NAMED_KEYS:
        v = NAMED_KEYS[name]
        return "{" + v + "}"
    if len(name) == 1:
        return "{" + name + "}" if name in SPECIALS else name
    raise ValueError(f"unknown key {name!r}")


def combo_to_pywinauto(combo: str) -> str:
    parts = [p.strip().lower() for p in combo.split("+") if p.strip()]
    if not parts:
        raise ValueError("empty key combo")
    mods, win, key = "", False, None
    for p in parts:
        if p in MODIFIERS:
            mods += MODIFIERS[p]
        elif p in WIN_NAMES:
            win = True
        elif key is None:
            key = p
        else:
            raise ValueError(f"more than one non-modifier key in {combo!r}")
    if key is None:
        raise ValueError(f"combo {combo!r} has no key, only modifiers")
    seq = mods + _key_token(key)
    if win:
        seq = "{VK_LWIN down}" + seq + "{VK_LWIN up}"
    return seq


def escape_text(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    out = []
    for ch in text:
        if ch == "\n":
            out.append("{ENTER}")
        elif ch == "\t":
            out.append("{TAB}")
        elif ch in SPECIALS:
            out.append("{" + ch + "}")
        else:
            out.append(ch)
    return "".join(out)


VK_RETURN = 0x0D
VK_TAB = 0x09


def text_to_events(text: str) -> list[tuple[str, object]]:
    """Pure: turn text into SendInput events, ("unicode", utf-16 code unit) or ("vk", virtual key)."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    events: list[tuple[str, object]] = []
    for ch in text:
        if ch == "\n":
            events.append(("vk", VK_RETURN))
        elif ch == "\t":
            events.append(("vk", VK_TAB))
        else:
            for unit in ch.encode("utf-16-le").decode("utf-16-le", "surrogatepass") if ord(ch) < 0x10000 else _surrogates(ch):
                events.append(("unicode", unit))
    return events


def _surrogates(ch: str) -> list[str]:
    cp = ord(ch) - 0x10000
    return [chr(0xD800 + (cp >> 10)), chr(0xDC00 + (cp & 0x3FF))]


# ---- Windows-only below -------------------------------------------------


def press(combo: str) -> dict:
    from pywinauto import keyboard

    seq = combo_to_pywinauto(combo)
    keyboard.send_keys(seq, pause=0.02)
    return {"sent": seq}


def _send_input_events(events: list[tuple[str, object]], pause: float = 0.005) -> None:
    import ctypes
    import time
    from ctypes import wintypes

    KEYEVENTF_KEYUP = 0x0002
    KEYEVENTF_UNICODE = 0x0004
    ULONG_PTR = ctypes.c_size_t

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                    ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]

    class _U(ctypes.Union):
        _fields_ = [("ki", KEYBDINPUT), ("pad", ctypes.c_byte * 32)]

    class INPUT(ctypes.Structure):
        _fields_ = [("type", wintypes.DWORD), ("u", _U)]

    def make(vk: int, scan: int, flags: int) -> INPUT:
        inp = INPUT()
        inp.type = 1
        inp.u.ki = KEYBDINPUT(vk, scan, flags, 0, 0)
        return inp

    send = ctypes.windll.user32.SendInput
    for kind, value in events:
        if kind == "vk":
            pair = (make(int(value), 0, 0), make(int(value), 0, KEYEVENTF_KEYUP))
        else:
            unit = ord(value)
            pair = (make(0, unit, KEYEVENTF_UNICODE), make(0, unit, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP))
        arr = (INPUT * 2)(*pair)
        if send(2, arr, ctypes.sizeof(INPUT)) != 2:
            raise OSError(f"SendInput failed: {ctypes.get_last_error()}")
        time.sleep(pause)


MODES = ("auto", "paste", "keys")


def effective_mode(text: str, mode: str = "auto") -> str:
    """paste: exact Unicode text through the clipboard + Ctrl+V (reliable in WinUI/XAML apps, which collapse queued
    Unicode key packets under load). keys: paced SendInput keystrokes (for controls that do not accept paste).
    auto: paste for anything longer than one character, keys for a single character or control character."""
    if mode not in MODES:
        raise ValueError(f"unknown mode {mode!r} (auto|paste|keys)")
    if mode != "auto":
        return mode
    return "paste" if len(text) > 1 else "keys"


def _paste_text(text: str) -> None:
    import time

    import win32clipboard
    import win32con

    from pywinauto import keyboard

    crlf = text.replace("\r\n", "\n").replace("\n", "\r\n")
    previous = None
    win32clipboard.OpenClipboard()
    try:
        try:
            previous = win32clipboard.GetClipboardData(win32con.CF_UNICODETEXT)
        except Exception:  # noqa: BLE001 - empty or non-text clipboard
            previous = None
        win32clipboard.EmptyClipboard()
        win32clipboard.SetClipboardData(win32con.CF_UNICODETEXT, crlf)
    finally:
        win32clipboard.CloseClipboard()
    keyboard.send_keys("^v", pause=0.02)
    time.sleep(0.3)  # let the target read the clipboard before it is restored
    if previous is not None:
        try:
            win32clipboard.OpenClipboard()
            win32clipboard.EmptyClipboard()
            win32clipboard.SetClipboardData(win32con.CF_UNICODETEXT, previous)
            win32clipboard.CloseClipboard()
        except Exception:  # noqa: BLE001
            pass


def type_text(text: str, delay_ms: int = 50, mode: str = "auto") -> dict:
    chosen = effective_mode(text, mode)
    if chosen == "paste":
        try:
            _paste_text(text)
            return {"typed": len(text), "mode": "paste"}
        except Exception as e:  # noqa: BLE001 - clipboard busy or unavailable: fall back to keystrokes
            fallback_reason = f"{type(e).__name__}: {e}"
        _send_input_events(text_to_events(text), pause=max(0, int(delay_ms)) / 1000.0)
        return {"typed": len(text), "mode": "keys", "note": f"paste failed ({fallback_reason}); typed instead"}
    _send_input_events(text_to_events(text), pause=max(0, int(delay_ms)) / 1000.0)
    return {"typed": len(text), "mode": "keys"}


def mouse(action: str, x: int, y: int, button: str = "left", delta: int = 0) -> dict:
    from pywinauto import mouse as m

    coords = (int(x), int(y))
    action = action.lower()
    if action == "click":
        m.click(button=button, coords=coords)
    elif action == "double":
        m.double_click(button=button, coords=coords)
    elif action == "right":
        m.right_click(coords=coords)
    elif action == "move":
        m.move(coords=coords)
    elif action == "down":
        m.press(button=button, coords=coords)
    elif action == "up":
        m.release(button=button, coords=coords)
    elif action == "scroll":
        m.scroll(coords=coords, wheel_dist=int(delta) if delta else 1)
    else:
        raise ValueError(f"unknown mouse action {action!r} (click|double|right|move|down|up|scroll)")
    return {"action": action, "x": coords[0], "y": coords[1]}

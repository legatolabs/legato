"""The mouse and keyboard on a Linux X11 screen through the XTEST extension (python-xlib), with the part of
pyautogui's interface that legato.local uses: click, doubleClick, rightClick, moveTo, dragTo, keyDown, keyUp, press,
hotkey, write, scroll, hscroll, size, position, failSafeCheck, FAILSAFE, PAUSE and FailSafeException.

On Linux, Legato used pyautogui for this. pyautogui needs five packages that are published only as source, so every
pip install built them (about 7 s of an 18 s install, and an install failure where the system's setuptools was old),
and it exits the process on import without tkinter. python-xlib is one pure-Python wheel. The key table and the rule
for which characters need Shift follow pyautogui's X11 backend (BSD-3-Clause, Al Sweigart), which this replaces.
"""
from __future__ import annotations

import time
from typing import Any

# pyautogui's names for keys that are not single characters, and the X keysym each one sends
NAMED = {
    "backspace": "BackSpace", "\b": "BackSpace", "tab": "Tab", "\t": "Tab", "enter": "Return", "return": "Return",
    "\n": "Return", "\r": "Return", "shift": "Shift_L", "ctrl": "Control_L", "alt": "Alt_L", "pause": "Pause",
    "capslock": "Caps_Lock", "esc": "Escape", "escape": "Escape", "pgup": "Page_Up", "pgdn": "Page_Down",
    "pageup": "Page_Up", "pagedown": "Page_Down", "end": "End", "home": "Home", "left": "Left", "up": "Up",
    "right": "Right", "down": "Down", "select": "Select", "print": "Print", "execute": "Execute", "prtsc": "Print",
    "prtscr": "Print", "prntscrn": "Print", "printscreen": "Print", "insert": "Insert", "del": "Delete",
    "delete": "Delete", "help": "Help", "win": "Super_L", "winleft": "Super_L", "winright": "Super_R",
    "command": "Super_L", "super": "Super_L", "apps": "Menu", "multiply": "KP_Multiply", "add": "KP_Add",
    "separator": "KP_Separator", "subtract": "KP_Subtract", "decimal": "KP_Decimal", "divide": "KP_Divide",
    "numlock": "Num_Lock", "scrolllock": "Scroll_Lock", "shiftleft": "Shift_L", "shiftright": "Shift_R",
    "ctrlleft": "Control_L", "ctrlright": "Control_R", "altleft": "Alt_L", "altright": "Alt_R", " ": "space",
    "space": "space", "\x1b": "Escape",
    **{f"num{i}": f"KP_{i}" for i in range(10)}, **{f"f{i}": f"F{i}" for i in range(1, 25)},
}
# punctuation: X names its keysyms
PUNCT = {"!": "exclam", "#": "numbersign", "%": "percent", "$": "dollar", "&": "ampersand", '"': "quotedbl",
         "'": "apostrophe", "(": "parenleft", ")": "parenright", "*": "asterisk", "=": "equal", "+": "plus",
         ",": "comma", "-": "minus", ".": "period", "/": "slash", ":": "colon", ";": "semicolon", "<": "less",
         ">": "greater", "?": "question", "@": "at", "[": "bracketleft", "]": "bracketright", "\\": "backslash",
         "^": "asciicircum", "_": "underscore", "`": "grave", "{": "braceleft", "|": "bar", "}": "braceright",
         "~": "asciitilde"}
SHIFTED = set('~!@#$%^&*()_+{}|:"<>?')      # pyautogui's US-layout rule, when the keymap can't tell
BUTTONS = {"left": 1, "middle": 2, "right": 3, 1: 1, 2: 2, 3: 3}


class FailSafeException(Exception):
    """The mouse was moved into a corner of the screen: the person's sign to stop (as in pyautogui)."""


class X11Input:
    """One X display's mouse and keyboard. Each call first checks the corner fail-safe and then waits PAUSE."""
    FailSafeException = FailSafeException

    def __init__(self, display: Any = None) -> None:
        from Xlib import X, XK
        from Xlib.display import Display
        from Xlib.ext import xtest
        self.X, self.XK, self._fake = X, XK, xtest.fake_input
        self._display = display or Display()
        if not self._display.has_extension("XTEST"):
            raise RuntimeError("this X server has no XTEST extension, so input cannot be sent")
        self.platformModule = self           # legato.local reads _display and keyboardMapping from here
        self.FAILSAFE, self.PAUSE = True, 0.1
        self.keyboardMapping: dict[str, int] = {}
        self._shift: dict[str, bool] = {}        # from the keymap: on some layouts < is its own key, not Shift+,
        for name in ("<", "shift"):
            self.keyboardMapping[name] = self._code(name)

    # ------------------------------------------------------------ the pieces
    def _code(self, key: str) -> int:
        """The keycode for one of pyautogui's key names or a single character; 0 when this keyboard has none."""
        if key in self.keyboardMapping:
            return self.keyboardMapping[key]
        name = NAMED.get(key if len(key) == 1 else key.lower()) or PUNCT.get(key) or key
        sym = self.XK.string_to_keysym(name)
        if not sym and len(key) == 1:
            sym = ord(key) if ord(key) < 0x100 else 0x01000000 | ord(key)
        code = self._display.keysym_to_keycode(sym) if sym else 0
        self.keyboardMapping[key] = code
        if code and len(key) == 1:                # Shift when the keymap has it as this key's shifted symbol
            plain, shifted = (self._display.keycode_to_keysym(code, i) for i in (0, 1))
            self._shift[key] = shifted == sym and plain != sym
        return code

    def _send(self, kind: int, detail: int, **kw: Any) -> None:
        self._fake(self._display, kind, detail, **kw)
        self._display.sync()

    def _pause(self) -> None:
        if self.PAUSE:
            time.sleep(self.PAUSE)

    def failSafeCheck(self) -> None:
        if not self.FAILSAFE:
            return
        x, y = self.position()
        w, h = self.size()
        if (x, y) in ((0, 0), (0, h - 1), (w - 1, 0), (w - 1, h - 1)):
            raise FailSafeException("the mouse was moved into a corner of the screen")

    # ------------------------------------------------------------ the screen
    def size(self) -> tuple[int, int]:
        s = self._display.screen()
        return s.width_in_pixels, s.height_in_pixels

    def position(self) -> tuple[int, int]:
        p = self._display.screen().root.query_pointer()
        return p.root_x, p.root_y

    # ------------------------------------------------------------ the mouse
    def _move(self, x: Any, y: Any) -> None:
        if x is not None and y is not None:
            self._send(self.X.MotionNotify, 0, x=int(x), y=int(y))

    def moveTo(self, x: Any = None, y: Any = None, duration: float = 0.0, **_: Any) -> None:
        self.failSafeCheck()
        self._move(x, y)
        self._pause()

    def mouseDown(self, x: Any = None, y: Any = None, button: Any = "left", **_: Any) -> None:
        self.failSafeCheck()
        self._move(x, y)
        self._send(self.X.ButtonPress, BUTTONS[button])
        self._pause()

    def mouseUp(self, x: Any = None, y: Any = None, button: Any = "left", **_: Any) -> None:
        self.failSafeCheck()
        self._move(x, y)
        self._send(self.X.ButtonRelease, BUTTONS[button])
        self._pause()

    def click(self, x: Any = None, y: Any = None, clicks: int = 1, interval: float = 0.0, button: Any = "left",
              **_: Any) -> None:
        self.failSafeCheck()
        self._move(x, y)
        for i in range(clicks):
            self._send(self.X.ButtonPress, BUTTONS[button])
            self._send(self.X.ButtonRelease, BUTTONS[button])
            if interval and i < clicks - 1:
                time.sleep(interval)
        self._pause()

    def doubleClick(self, x: Any = None, y: Any = None, interval: float = 0.0, button: Any = "left", **_: Any) -> None:
        self.click(x, y, clicks=2, interval=interval, button=button)

    def rightClick(self, x: Any = None, y: Any = None, **_: Any) -> None:
        self.click(x, y, button="right")

    def dragTo(self, x: Any, y: Any, duration: float = 0.0, button: Any = "left", **_: Any) -> None:
        self.failSafeCheck()
        x0, y0 = self.position()
        self._send(self.X.ButtonPress, BUTTONS[button])
        steps = max(1, int(duration / 0.01))
        for i in range(1, steps + 1):             # moved in steps, as a hand would: apps ignore a jump
            self._move(x0 + (x - x0) * i / steps, y0 + (y - y0) * i / steps)
            if duration:
                time.sleep(duration / steps)
        self._send(self.X.ButtonRelease, BUTTONS[button])
        self._pause()

    def _wheel(self, clicks: int, up: int, down: int) -> None:
        self.failSafeCheck()
        for _ in range(abs(int(clicks))):
            b = up if clicks > 0 else down
            self._send(self.X.ButtonPress, b)
            self._send(self.X.ButtonRelease, b)
        self._pause()

    def scroll(self, clicks: int, x: Any = None, y: Any = None, **_: Any) -> None:
        self._move(x, y)
        self._wheel(clicks, 4, 5)                 # up, down

    def hscroll(self, clicks: int, x: Any = None, y: Any = None, **_: Any) -> None:
        self._move(x, y)
        self._wheel(clicks, 7, 6)                 # right, left

    # ------------------------------------------------------------ the keyboard
    def _down(self, key: str) -> None:
        code = self._code(key)
        if not code:
            return                                # as pyautogui: a key this keyboard has no code for is skipped
        shift = self._shift.get(key, len(key) == 1 and (key.isupper() or key in SHIFTED))
        if shift:
            self._send(self.X.KeyPress, self._code("shift"))
        self._send(self.X.KeyPress, code)
        if shift:
            self._send(self.X.KeyRelease, self._code("shift"))

    def _up(self, key: str) -> None:
        code = self._code(key)
        if code:
            self._send(self.X.KeyRelease, code)

    def keyDown(self, key: str, **_: Any) -> None:
        self.failSafeCheck()
        self._down(key if len(key) == 1 else key.lower())
        self._pause()

    def keyUp(self, key: str, **_: Any) -> None:
        self.failSafeCheck()
        self._up(key if len(key) == 1 else key.lower())
        self._pause()

    def press(self, keys: Any, presses: int = 1, interval: float = 0.0, **_: Any) -> None:
        self.failSafeCheck()
        for k in [keys] if isinstance(keys, str) else list(keys):
            k = k if len(k) == 1 else k.lower()
            for _ in range(presses):
                self._down(k)
                self._up(k)
                if interval:
                    time.sleep(interval)
        self._pause()

    def hotkey(self, *keys: str, **_: Any) -> None:
        self.failSafeCheck()
        keys = tuple(k if len(k) == 1 else k.lower() for k in keys)
        for k in keys:
            self._down(k)
        for k in reversed(keys):
            self._up(k)
        self._pause()

    def write(self, text: str, interval: float = 0.0, **_: Any) -> None:
        self.failSafeCheck()
        for c in text:
            self._down(c)
            self._up(c)
            if interval:
                time.sleep(interval)
        self._pause()

    typewrite = write

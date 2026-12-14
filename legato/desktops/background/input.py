"""What background mode does: key events posted to the app's process, and clicks and scrolls through
Accessibility (press, focus, select, place the insertion point), or refused with the reason."""
from __future__ import annotations

import re
import time
from typing import Any

from legato import safety
from legato.actions import Action
from legato.desktops.background.common import CHROMIUM, FIREFOX, ROLE_NAMES, TEXT_ROLES, _same, _str, _url
from legato.desktops.env import DesktopError

# macOS virtual key codes (ANSI layout) for the names LocalEnv.key() produces
KEYCODES = {
    "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8, "v": 9, "b": 11, "q": 12, "w": 13,
    "e": 14, "r": 15, "y": 16, "t": 17, "1": 18, "2": 19, "3": 20, "4": 21, "6": 22, "5": 23, "=": 24, "9": 25,
    "7": 26, "-": 27, "8": 28, "0": 29, "]": 30, "o": 31, "u": 32, "[": 33, "i": 34, "p": 35, "l": 37, "j": 38,
    "'": 39, "k": 40, ";": 41, "\\": 42, ",": 43, "/": 44, "n": 45, "m": 46, ".": 47, "`": 50,
    "enter": 36, "tab": 48, "space": 49, "backspace": 51, "esc": 53, "delete": 117, "home": 115, "end": 119,
    "pageup": 116, "pagedown": 121, "left": 123, "right": 124, "down": 125, "up": 126,
    "f1": 122, "f2": 120, "f3": 99, "f4": 118, "f5": 96, "f6": 97, "f7": 98, "f8": 100, "f9": 101, "f10": 109,
    "f11": 103, "f12": 111,
}


FLAGS = {"command": 1 << 20, "shift": 1 << 17, "alt": 1 << 19, "ctrl": 1 << 18}


EDIT_COMMANDS = {"a", "z"}        # cmd+a, cmd+z, cmd+shift+z: in a Chrome page of its own, sent to the page

# modifier names -> DevTools' modifier bits (a Chrome of its own, legato.desktops.background.cdp)
CDP_MODIFIERS = {"alt": 1, "option": 1, "ctrl": 2, "control": 2, "command": 4, "cmd": 4, "meta": 4, "shift": 8}


SHIFTED = '~!@#$%^&*()_+{}|:"<>?'


STOP_ROLES = {"AXWindow", "AXApplication", "AXWebArea", "AXScrollArea", "AXSheet", "AXDialog"}


PRESS = ("AXPress", "AXPick", "AXConfirm")


HIDES = re.compile(r"(cmd|command|super|meta)(\+(alt|option))?\+[hm]")   # hide the app, minimize the window


# shortcuts the system handles, not the app: posted to the app they do nothing (cmd+space then typed "Terminal" into
# the document), so they are refused: (flags, key) -> what it is
SYSTEM_KEYS = {(1 << 20, "space"): "Spotlight", (1 << 18, "space"): "Spotlight or the input source",
               ((1 << 20) | (1 << 19), "space"): "Finder search", (1 << 20, "tab"): "the app switcher",
               ((1 << 20) | (1 << 17), "tab"): "the app switcher", ((1 << 20) | (1 << 19), "esc"): "Force Quit",
               ((1 << 20) | (1 << 18), "q"): "Lock Screen", ((1 << 20) | (1 << 18), "f"): "full screen",
               ((1 << 20) | (1 << 19), "d"): "the Dock", (1 << 18, "up"): "Mission Control",
               (1 << 18, "down"): "App Exposé", (1 << 18, "left"): "switching Spaces",
               (1 << 18, "right"): "switching Spaces"}


# menu items whose sheet or dialog can't be worked from the back (TextEdit's Save opened a sheet no click could reach;
# Cmd+Shift+S ran Duplicate, and Cmd+S then opened a Save sheet on the copy): refused whether they're on or off
FILE_ITEMS = re.compile(r"(save|duplicate|export|print|revert|rename|move to)\b", re.I)


# the title bar's buttons (the window's attribute and the button's subrole have the same name)
WINDOW_BUTTONS = {"AXCloseButton": "close", "AXMinimizeButton": "minimize", "AXZoomButton": "zoom",
                  "AXFullScreenButton": "full screen"}


CONTROL_ROLES = {"AXButton", "AXLink", "AXCheckBox", "AXRadioButton", "AXPopUpButton", "AXMenuButton", "AXMenuItem",
                 "AXTab", "AXDisclosureTriangle", "AXComboBox", "AXSlider"}


FORMAT_ROLES = {"AXCheckBox", "AXButton", "AXPopUpButton", "AXMenuButton", "AXColorWell", "AXComboBox",
                "AXRadioButton", "AXMenuItem"}


# Font changes go through the font manager to the first responder of the app's key window, and an app in the back has
# none: in TextEdit the format bar's Bold and Italic look switched on while the text stays Helvetica, and Format >
# Font > Bold is off (checked on 24 Nov through AXAttributedStringForRange). Underline and alignment do apply.
FONT_CONTROLS = {"bold", "italic", "typeface", "style", "font size", "bigger", "smaller", "show fonts", "font family"}


class Input:
    """BackgroundEnv's hands: act() and each kind of action, through the app's process and Accessibility."""

    # ------------------------------------------------------------ acting
    def act(self, action: Action):
        if action.type == "key" and action.keys and HIDES.fullmatch(action.keys.lower().replace("ctrl", "cmd")):
            raise safety.Unavailable(f"{action.keys} would hide or minimize {self.app}'s window, the one this agent "
                                     "works in")
        if action.type == "key" and action.keys:
            for combo in action.keys.split():
                if what := self._system_key(combo):
                    raise safety.Unavailable(f"key {combo}: that is {what}, which the system handles, not {self.app}; "
                                             f"in the background it would only reach {self.app}, and what is typed "
                                             f"next would land in the window. This desktop works in {self.app}'s "
                                             "window only: use its menus and shortcuts, and another desktop for "
                                             "another app")
        before = self.m.front_pid()
        self._acting = True                       # a window that appears now is its own (a document it opens)
        try:
            if action.type in ("key", "type") and self._focus_own() is False:
                raise safety.Unavailable(f"{action.describe()}: another {self.app} window has the keyboard right now "
                                         "(the person's, or another agent's), so the keys were not sent; try again")
            return super().act(action)
        finally:
            self._acting = False
            self.give_back_front(before)

    def _system_key(self, combo: str) -> str | None:
        flags, keys = 0, []
        for n in (self.key(k) for k in combo.split("+") if k):
            if n in FLAGS:
                flags |= FLAGS[n]
            elif n in ("command", "cmd", "win"):
                flags |= FLAGS["command"]
            else:
                keys.append(n.lower())
        return SYSTEM_KEYS.get((flags, keys[0])) if len(keys) == 1 else None

    def _exec(self, a: Action) -> None:
        t = a.type
        if t in ("click", "double_click", "triple_click", "right_click"):
            if a.x is None or a.y is None:
                raise safety.Unavailable(f"{t} needs x and y")
            self._click(t, *self._screen(a.x, a.y), a)
        elif t == "type":
            self._type(a.text or "")
        elif t == "key":
            for combo in (a.keys or "").split():
                self._chord([self.key(k) for k in combo.split("+") if k], combo)
        elif t == "scroll":
            self._scroll(a)
        elif t == "drag":
            raise safety.Unavailable("drag: background mode can't drag; use the keyboard or the app's menus")
        elif t == "wait":
            time.sleep(1.0)

    def _type(self, text: str) -> None:
        text = text.replace("\r\n", "\n")
        if (focus := self._devtools_focus()) is not None:
            self._devtools_type(text, *focus)
            return
        left = self._insert(text)
        self._keys(left)

    def _insert(self, text: str) -> str:
        """Put `text` in the focused text area or field through Accessibility, exactly as given: as key presses, an
        app's automatic capitalisation, spelling and quotes change it (TextEdit wrote "alpha" as "Alpha", and a run
        spent 2.5 minutes retyping a list against it). A field's newlines stay Return presses, which submit it. Not
        in a browser (a web page's scripts listen for keys), a secure field, or an app whose text doesn't change when
        asked (it then gets keys). Returns what is left to type as keys."""
        if not text or self.app.strip().lower() in ("safari", "com.apple.safari") or CHROMIUM.search(self.app) \
                or FIREFOX.match(self.app.strip()):
            return text
        el = self.m.attr(self.m.app, "AXFocusedUIElement")
        role = self.m.attr(el, "AXRole") if el is not None else None
        if role not in ("AXTextArea", "AXTextField", "AXComboBox", "AXSearchField") or self._owns(el) is False:
            return text
        parts = [text] if role == "AXTextArea" else text.split("\n")
        for i, part in enumerate(parts):
            if i:
                self.m.key(KEYCODES["enter"])
            if not part:
                continue
            before = self.m.attr(el, "AXValue")
            if not isinstance(before, str) or not self.m.set(el, "AXSelectedText", part) \
                    or self.m.attr(el, "AXValue") == before:
                return "\n".join(parts[i:])          # it didn't take: keys from here
        return ""

    def _keys(self, text: str) -> None:
        for ch in text:
            if ch == "\n":
                self.m.key(KEYCODES["enter"])
            elif ch == "\t":
                self.m.key(KEYCODES["tab"])
            else:
                self.m.key(KEYCODES.get(ch.lower(), 0), 0, char=ch)

    def _chord(self, names: list[str], shown: str = "") -> None:
        flags, keys = 0, []
        for n in names:
            if n in FLAGS:
                flags |= FLAGS[n]
            elif n in ("command", "cmd", "win"):
                flags |= FLAGS["command"]
            else:
                keys.append(n)
        if not keys:
            raise safety.Unavailable(f"key {shown}: a modifier on its own does nothing in background mode")
        if flags & FLAGS["command"] and len(keys) == 1:
            k = keys[0].lower()
            if k in ("c", "x", "v") and not flags & ~(FLAGS["command"] | FLAGS["shift"] | FLAGS["alt"]):
                raise safety.Unavailable(f"key {shown}: copy, cut and paste use the clipboard, which is the person's "
                                         "in background mode; type the text instead")
            if k in EDIT_COMMANDS and (focus := self._devtools_focus()) is not None and focus[1] == "page":
                self._devtools_keys(keys, flags, shown, *focus)       # the page's own Select All, Undo, Redo
                return
            if k == "a" and flags == FLAGS["command"] and self._select_all():
                return
            if self._menu(keys[0], flags):
                return                            # a menu's shortcut: posted keys don't reach menus in the back
        if (focus := self._devtools_focus()) is not None:
            self._devtools_keys(keys, flags, shown, *focus)
            return
        for k in keys:
            code = KEYCODES.get(k.lower())
            if code is None:
                raise safety.Unavailable(f"key {shown}: {k!r} has no key code here")
            extra = FLAGS["shift"] if len(k) == 1 and (k.isupper() or k in SHIFTED) else 0
            self.m.key(code, flags | extra)

    # ------------------------------------------------------------ Chrome of its own: over DevTools
    def _devtools_focus(self) -> tuple[Any, str, Any] | None:
        """For a Chrome of its own: (DevTools, "page", its page) when the keyboard focus is in its window's page,
        (DevTools, "field", the field) when it is in a text field of Chrome's own (the address field), else None."""
        dt = getattr(self.m, "devtools", None)
        if dt is None:
            return None
        el = self.m.attr(self.m.app, "AXFocusedUIElement")
        role = self.m.attr(el, "AXRole") if el is not None else None
        if el is not None and role != "AXWebArea" and not self._in_web_page(el):
            return (dt, "field", el) if role in TEXT_ROLES else None
        win = self._ax_window()
        page = self._find_role(win, "AXWebArea", limit=500) if win is not None else None
        return (dt, "page", page) if page is not None else None

    def _devtools_type(self, text: str, dt: Any, where: str, el: Any) -> None:
        """Type into Chrome's page as text input (newlines as Return), or set the address field's text and, with a
        newline, go where it says: Chrome takes no posted keys from the back."""
        if where == "field":                     # the address field: what is typed replaces it, as on a click there
            line = text.partition("\n")[0]
            if not self.m.set(el, "AXValue", line):
                raise safety.Unavailable(f"typing into {self.app}'s {self.m.attr(el, 'AXRole')} didn't take")
            if "\n" in text:
                self._go(dt, _str(self.m.attr(el, "AXValue")))
            return
        url = _url(self.m.attr(el, "AXURL"))
        for i, part in enumerate(text.split("\n")):
            if i:
                dt.key(url, "enter")
            if part:
                dt.insert_text(url, part)

    def _devtools_keys(self, keys: list[str], flags: int, shown: str, dt: Any, where: str, el: Any) -> None:
        mods = sum(CDP_MODIFIERS[name] for name, bit in FLAGS.items() if flags & bit)
        if where == "field":
            if [k.lower() for k in keys] == ["enter"] and not mods:
                self._go(dt, _str(self.m.attr(el, "AXValue")))
                return
            raise safety.Unavailable(f"key {shown}: {self.app}'s own fields take no keys in background mode; type the "
                                     "address and press Return, or use the page")
        url = _url(self.m.attr(el, "AXURL"))
        for k in keys:
            try:
                dt.key(url, k if len(k) == 1 else k.lower(), mods)
            except DesktopError:
                raise safety.Unavailable(f"key {shown}: {k!r} can't be sent to {self.app}'s page") from None

    def _go(self, dt: Any, typed: str) -> None:
        """Open what was typed in the address field, in its window's tab: an address, else a search."""
        from urllib.parse import quote_plus
        t = typed.strip()
        to = (t if re.match(r"[a-z][\w+.-]*:", t, re.I) else f"https://{t}" if "." in t and " " not in t
              else f"https://www.google.com/search?q={quote_plus(t)}")
        win = self._ax_window()
        page = self._find_role(win, "AXWebArea", limit=500) if win is not None else None
        dt.navigate(_url(self.m.attr(page, "AXURL")) if page is not None else "", to)

    def _select_all(self) -> bool:
        """Select all the text in the focused field. Select All's menu item is off while the app is in the back."""
        el = self.m.attr(self.m.app, "AXFocusedUIElement")
        if el is None or self.m.attr(el, "AXRole") not in TEXT_ROLES:
            return False
        return self.m.set(el, "AXSelectedTextRange", (0, len(str(self.m.attr(el, "AXValue") or ""))))

    def _menu_item(self, key: str, flags: int) -> Any:
        """The app's menu item whose shortcut is `flags`+`key`, or None."""
        if len(key) != 1:
            return None
        want = ((1 if flags & FLAGS["shift"] or key.isupper() else 0) | (2 if flags & FLAGS["alt"] else 0)
                | (4 if flags & FLAGS["ctrl"] else 0))
        todo, seen = list(self.m.attr(self.m.app, "AXMenuBar") and [self.m.attr(self.m.app, "AXMenuBar")] or []), 0
        while todo and seen < 4000:
            node = todo.pop()
            seen += 1
            ch = self.m.attr(node, "AXMenuItemCmdChar")
            if ch and str(ch).lower() == key.lower() and int(self.m.attr(node, "AXMenuItemCmdModifiers") or 0) == want:
                return node
            todo.extend(self.m.attr(node, "AXChildren") or [])
        return None

    def _menu(self, key: str, flags: int) -> bool:
        """Press the app's menu item whose shortcut is `flags`+`key` (Select All for cmd+a). An app in the back
        handles key presses posted to it, but its menus never see them. False when no item has that shortcut."""
        node = self._menu_item(key, flags)
        if node is None:
            return False
        title = _str(self.m.attr(node, "AXTitle"))
        if FILE_ITEMS.match(title.strip()):          # on or off: a sheet it opens can't be worked from the back
            raise safety.Unavailable(f"key {key}: {title} isn't possible in background mode: saving, duplicating, "
                                     "exporting and printing aren't, by key, menu or button. If the task needs it, "
                                     "call fail and say so")
        if self.m.attr(node, "AXEnabled") is False:
            item = self.m.attr(node, "AXTitle")
            if self._toolbar_instead(_str(item)):
                return True
            if _str(item).lower() in FONT_CONTROLS:
                raise safety.Unavailable(f"key {key}: {self._no_format(item)}")
            raise safety.Unavailable(f"key {key}: its menu item ({item}) is turned off while the app is in the back; "
                                     "do it another way")
        return self.m.perform(node, "AXPress")

    def _toolbar_instead(self, item: str) -> bool:
        """Press the window's toolbar button for a menu item that is off in the back: Safari's Reload Page (cmd+R),
        Back and Forward are, while its toolbar's Reload, Back and Forward buttons still work. False if none."""
        word = (item.lower().split() or [""])[0]
        if word not in ("reload", "back", "forward", "stop"):
            return False
        try:
            win = self._ax_window()
        except DesktopError:
            return False
        todo, seen = [win] if win is not None else [], 0
        while todo and seen < 600:
            node = todo.pop(0)
            seen += 1
            a = self._attrs(node, ["AXRole", "AXTitle", "AXDescription", "AXChildren"])
            if a.get("AXRole") == "AXWebArea":
                continue                          # the page's own buttons are not the browser's
            label = f"{_str(a.get('AXDescription'))} {_str(a.get('AXTitle'))}".lower()
            if a.get("AXRole") == "AXButton" and re.search(rf"\b{word}\b", label) and "AXPress" in self.m.actions(node):
                return self.m.perform(node, "AXPress")
            todo.extend(a.get("AXChildren") or [])
        return False

    def _no_format(self, what: Any) -> str:
        return (f"{what or 'font'}: changing the font (bold, italic, typeface, size) isn't possible in the background, "
                f"since {self.app} applies it only while it is the app in front: its controls may look switched on "
                "while the text stays as it was. Don't report it as done: say it was not possible here (it needs the "
                "whole screen)")

    def _format_control(self, el: Any) -> str | None:
        """The name of a font control (TextEdit's format bar: bold, italic, font size...), else None."""
        if el is None or self.m.attr(el, "AXRole") not in FORMAT_ROLES:
            return None
        for name in ("AXDescription", "AXTitle"):
            v = _str(self.m.attr(el, name)).lower()
            if v in FONT_CONTROLS:
                return None if self._in_web_page(el) else v     # a web editor's own buttons do work
        return None

    # clicks, through Accessibility
    def _kind(self, el: Any) -> str | None:
        role = self.m.attr(el, "AXRole")
        if role in TEXT_ROLES:
            return "text"
        if any(p in self.m.actions(el) for p in PRESS):
            return "press"
        if self.m.settable(el, "AXSelected"):
            return "select"
        return None

    def _in_page(self, el: Any, x: float, y: float) -> Any:
        """In a web page, the smallest element at (x, y) that can be pressed, focused or selected. Chrome's own hit
        test answers with an inline link whose frame spans the whole line, so a button beside it gets the link."""
        page, node = None, el
        for _ in range(15):
            if node is None:
                break
            if self.m.attr(node, "AXRole") == "AXWebArea":
                page = node
                break
            node = self.m.attr(node, "AXParent")
        if page is None:
            return None
        best, best_area, todo, seen = None, None, [page], 0
        while todo and seen < 5000:
            node = todo.pop()
            seen += 1
            f = self.m.frame(node)
            inside = f is not None and f[0] <= x < f[0] + f[2] and f[1] <= y < f[1] + f[3]
            if f is not None and not inside and self.m.attr(node, "AXRole") != "AXWebArea":
                continue                          # nothing under the point down here
            if inside and node is not page and self._kind(node) is not None:
                area = f[2] * f[3]
                if best_area is None or area < best_area:
                    best, best_area = node, area
            todo.extend(self.m.attr(node, "AXChildren") or [])
        return best

    def _target(self, x: float, y: float) -> tuple[str, Any]:
        """(what to do, element) for a click at screen (x, y): "text", "press", "select", or ("none", element)."""
        el = self._hit(x, y)
        if el is None:
            return "none", None
        if (inner := self._in_page(el, x, y)) is not None:
            return self._kind(inner), inner
        hit, depth = el, 0
        while el is not None and depth < 8:
            role = self.m.attr(el, "AXRole")
            if role in TEXT_ROLES:
                return "text", el
            acts = self.m.actions(el)
            if any(p in acts for p in PRESS):
                return "press", el
            if self.m.settable(el, "AXSelected"):
                return "select", el
            if role in STOP_ROLES:
                break
            el, depth = self.m.attr(el, "AXParent"), depth + 1
        return "none", hit

    def _hit(self, x: float, y: float) -> Any:
        """The element at screen point (x, y) in its own window. The app's hit test answers for the app's front window
        there, which can be another one (the person's, or another desktop's: a click on desktop 1 pressed desktop 2's
        button): then its window is raised among the app's windows (the app stays in the back) and asked again."""
        el = self.m.element_at(x, y)
        if el is None or self._owns(el) is not False:
            return el
        win = self._ax_window()
        if win is not None and "AXRaise" in self.m.actions(win):
            self.m.perform(win, "AXRaise")            # takes effect within 0.1 s (Safari, two windows)
            end = time.monotonic() + 0.6
            while True:
                el = self.m.element_at(x, y)
                if el is None or self._owns(el) is not False:
                    return el
                if time.monotonic() > end:
                    break
                time.sleep(0.03)
        raise safety.Unavailable("another window covers that point of this desktop's window, so nothing was done "
                                 "there")

    def _owns(self, el: Any) -> bool | None:
        """Is `el` in the window this desktop works in? None when it can't be told."""
        top = self.m.attr(el, "AXWindow") or self.m.attr(el, "AXTopLevelUIElement")
        mine = self._ax_window() if top is not None else None
        if top is None or mine is None:
            return None
        if top == mine:
            return True
        # a sheet of its window: the sheet's own parent is the window
        return self.m.attr(top, "AXRole") == "AXSheet" and self.m.attr(top, "AXParent") == mine

    def _in_web_page(self, el: Any) -> bool:
        node = el
        for _ in range(20):
            node = self.m.attr(node, "AXParent")
            if node is None:
                return False
            if self.m.attr(node, "AXRole") == "AXWebArea":
                return True
        return False

    def _ax_window(self) -> Any:
        """The Accessibility element of the window the screenshots show: the one it opened, else the app's window with
        the same frame (and title, when two have the same frame), else the window a sheet in front hangs from. Never
        a window of the person's in its place."""
        w = self.win or self.window()
        made = self._ax.get(w["id"])
        if made is not None and _same(self.m.frame(made), w):
            return made
        wins = list(self.m.attr(self.m.app, "AXWindows") or [])
        same = [el for el in wins if _same(self.m.frame(el), w)]
        if len(same) > 1 and w.get("name"):
            same = [el for el in same if _str(self.m.attr(el, "AXTitle")) == w["name"]] or same[:1]
        if same:
            return same[0]
        return next((el for el in wins if any(self.m.attr(k, "AXRole") == "AXSheet" and _same(self.m.frame(k), w)
                                                for k in self.m.attr(el, "AXChildren") or [])), None)

    def _window_button(self, x: float, y: float, el: Any = None) -> str | None:
        """"close", "minimize", "zoom" or "full screen" when screen point (x, y), or the element `el` hit there, is
        that button of the window's title bar. The buttons come from the window's own attributes, so they are found
        wherever the app draws them."""
        if el is not None and (sub := self.m.attr(el, "AXSubrole")) in WINDOW_BUTTONS:
            parent = self.m.attr(el, "AXParent")
            if parent is not None and self.m.attr(parent, "AXRole") == "AXWindow":    # not a tab's close button
                return WINDOW_BUTTONS[sub]
        win = self._ax_window()
        for name, what in WINDOW_BUTTONS.items():
            b = self.m.attr(win, name) if win is not None else None
            f = self.m.frame(b) if b is not None else None
            if f is not None and f[0] - 2 <= x < f[0] + f[2] + 2 and f[1] - 2 <= y < f[1] + f[3] + 2:
                return what
        return None

    def _click(self, t: str, x: float, y: float, a: Action) -> None:
        what = a.describe()
        if (dt := getattr(self.m, "devtools", None)) is not None and (page := self._page_at(x, y)) is not None:
            f = self.m.frame(page)
            mods = sum(CDP_MODIFIERS.get(k.lower(), 0) for k in re.split(r"[+ ]", a.keys or "") if k)
            dt.click(_url(self.m.attr(page, "AXURL")), x - f[0], y - f[1], modifiers=mods,
                     button="right" if t == "right_click" else "left",
                     count={"double_click": 2, "triple_click": 3}.get(t, 1))
            self.target = ("devtools", f"page point ({x - f[0]:.0f}, {y - f[1]:.0f})")
            return
        kind, el = self._target(x, y)
        if fmt := self._format_control(el):
            raise safety.Unavailable(f"{what}: {self._no_format(fmt)}")
        if button := self._window_button(x, y, el):
            # pressing them from the back left TextEdit not answering; and the agent needs the window as it is
            raise safety.Unavailable(f"{what}: that is the window's {button} button, which background mode doesn't "
                                     f"press: {self.app}'s window has to stay as it is. When the task is done, say so "
                                     "instead")
        self.target = (kind, None if el is None else f"{self.m.attr(el, 'AXRole')} {self.m.attr(el, 'AXTitle') or ''}"
                       f" {self.m.frame(el) if hasattr(self.m, 'frame') else ''}".strip())
        if t == "right_click":
            node = el
            for _ in range(8):
                if node is None:
                    break
                if "AXShowMenu" in self.m.actions(node):
                    self.m.perform(node, "AXShowMenu")
                    return
                node = self.m.attr(node, "AXParent")
            raise safety.Unavailable(f"{what}: nothing there has a menu in background mode")
        if kind == "text":
            self._click_text(t, el, x, y)
            return
        if kind == "none":
            role = self.m.attr(el, "AXRole") if el is not None else None
            if role in CONTROL_ROLES and CHROMIUM.search(self.app) and self._in_web_page(el):
                name = ROLE_NAMES.get(role) or role[2:].lower()
                who = "Chrome" if re.search("chrom", self.app, re.I) else self.app
                raise safety.Unavailable(f"{what}: {who} ignores background clicks on web pages, so the {name} there "
                                         "was not pressed. Use the keyboard (Tab to it, then space or Return), or open "
                                         'the page in Safari: desktop_open(app="Safari", url=...)')
            there = "nothing at that point can" if role is None else f"the {role} at that point can't"
            raise safety.Unavailable(f"{what}: {there} be pressed, focused or selected in background mode; click a "
                                     "button, link, field or row, or use the keyboard")
        if a.keys:
            raise safety.Unavailable(f"{what}: a click with keys held isn't possible in background mode")
        if t == "triple_click":
            raise safety.Unavailable(f"{what}: a triple click is only possible in text in background mode")
        if kind == "press":
            acts = self.m.actions(el)
            self.m.perform(el, next(p for p in PRESS if p in acts))
            if t == "double_click":
                if "AXOpen" in acts:
                    self.m.perform(el, "AXOpen")
                else:
                    self.m.perform(el, next(p for p in PRESS if p in acts))
            return
        # select
        self.m.set(el, "AXSelected", True)
        if t == "double_click":
            acts = self.m.actions(el)
            if "AXOpen" in acts:
                self.m.perform(el, "AXOpen")
            else:
                raise safety.Unavailable(f"{what}: selected it, but opening it needs a double click, which isn't "
                                         "possible in background mode; press the app's Open shortcut (cmd+o or "
                                         "cmd+Down) instead")

    def _click_text(self, t: str, el: Any, x: float, y: float) -> None:
        """Focus a text element and place the insertion point at (x, y); a double click selects the word there, a
        triple click the line."""
        self.m.set(el, "AXFocused", True)
        i = self.m.index_at(el, x, y)
        if i is None:
            if t != "click":
                why = getattr(self.m, "why", "")
                raise safety.Unavailable(f"{t.replace('_', ' ')}: focused the field, but can't tell which "
                                         f"text is at that point in background mode ({why}); select with the keyboard")
            return
        if t == "click":
            self.m.set(el, "AXSelectedTextRange", (i, 0))
            return
        s = str(self.m.attr(el, "AXValue") or "")
        i = min(i, len(s))
        if t == "double_click":
            a = b = i
            while a > 0 and re.match(r"\w", s[a - 1]):
                a -= 1
            while b < len(s) and re.match(r"\w", s[b]):
                b += 1
        else:
            a = s.rfind("\n", 0, i) + 1
            b = s.find("\n", i)
            b = len(s) if b < 0 else b
        self.m.set(el, "AXSelectedTextRange", (a, b - a))

    def _scroll(self, a: Action) -> None:
        w = self.win or self.window()
        x, y = (a.x, a.y) if a.x is not None and a.y is not None else (w["w"] / 2, w["h"] / 2)
        sx, sy = self._screen(x, y)
        if (dt := getattr(self.m, "devtools", None)) is not None and (page := self._page_at(sx, sy)) is not None:
            f, d, n = self.m.frame(page), a.direction or "down", a.amount or 3
            step = 100.0 * n * (1 if d in ("down", "right") else -1)        # about three lines per wheel step
            dt.wheel(_url(self.m.attr(page, "AXURL")), sx - f[0], sy - f[1], *((step, 0.0) if d in ("left", "right")
                                                                             else (0.0, step)))
            return
        el = self._hit(sx, sy)
        if el is None or self.m.attr(el, "AXRole") in ("AXWindow", "AXApplication"):
            el = self._page_at(sx, sy) or el      # Chrome's hit test can come back empty over its page
        hit = self.m.attr(el, "AXRole") if el is not None else None
        d, n = a.direction or "down", a.amount or 3
        vertical = d in ("up", "down")
        page_action = {"down": "AXScrollDownByPage", "up": "AXScrollUpByPage", "left": "AXScrollLeftByPage",
                       "right": "AXScrollRightByPage"}[d]
        areas, web = [], None
        for _ in range(12):
            if el is None:
                break
            bar = self.m.scroll_bar(el, vertical)
            if bar is not None and self.m.settable(bar, "AXValue"):
                v = float(self.m.attr(bar, "AXValue") or 0.0)
                step = 0.1 * n * (1 if d in ("down", "right") else -1)
                self.m.set(bar, "AXValue", min(1.0, max(0.0, v + step)))
                return
            role = self.m.attr(el, "AXRole")
            if role == "AXWebArea":
                web = web or el
                if vertical and self._scroll_page(el, d, n):
                    return
            if role == "AXScrollArea":
                areas.append(el)
            el = self.m.attr(el, "AXParent")
        page = web or self._page_at(sx, sy)       # Chrome's hit test can answer with an element outside its page
        if web is None and page is not None and vertical and self._scroll_page(page, d, n):
            return
        if page is not None and self.m.set(page, "AXFocused", True):
            # Chrome shows no scroll bar and nothing past the visible edge to Accessibility, but its page scrolls
            # with the arrow keys once it has the focus (about 40 points a press: three per wheel step)
            for _ in range(3 * n):
                self.m.key(KEYCODES[d])
            return
        for area in areas:                        # no scroll bar to move: a page at a time, if the area can
            if page_action in self.m.actions(area):
                self.m.perform(area, page_action)
                return
        raise safety.Unavailable(f"scroll {d}: nothing under that point ({hit or 'nothing'}) scrolls in background "
                                 "mode; try Page Down or the arrow keys")

    def _page_at(self, x: float, y: float) -> Any:
        """The web page (AXWebArea) in the app's windows that covers screen point (x, y), if any."""
        win = self._ax_window()
        if win is None and self.kind == "attached":     # its window has no frame to match: the app's front one
            win = next(iter(self.m.attr(self.m.app, "AXWindows") or []), None)
        todo, seen = [win] if win is not None else [], 0
        while todo and seen < 3000:
            node = todo.pop()
            seen += 1
            if self.m.attr(node, "AXRole") == "AXWebArea":
                f = self.m.frame(node)
                if f is not None and f[0] <= x < f[0] + f[2] and f[1] <= y < f[1] + f[3]:
                    return node
                continue
            todo.extend(self.m.attr(node, "AXChildren") or [])
        return None

    def _scroll_page(self, page: Any, d: str, n: int) -> bool:
        """Scroll a web page that shows no scroll bar (Chrome): bring the element about `n` tenths of a screen past
        the visible edge into view. False when there is none."""
        view = self.m.frame(self.m.attr(page, "AXParent") or page) or self.m.frame(page)
        if view is None:
            return False
        top, bottom = view[1], view[1] + view[3]
        goal = bottom + 0.1 * n * view[3] if d == "down" else top - 0.1 * n * view[3]
        best, gap, todo, seen = None, None, list(self.m.attr(page, "AXChildren") or []), 0
        while todo and seen < 5000:
            node = todo.pop()
            seen += 1
            f = self.m.frame(node)
            if f is not None and f[3] > 0 and f[3] < view[3]:
                edge = f[1] + f[3] if d == "down" else f[1]
                past = edge > bottom + 1 if d == "down" else edge < top - 1
                if past and "AXScrollToVisible" in self.m.actions(node) and (gap is None or abs(edge - goal) < gap):
                    best, gap = node, abs(edge - goal)
            todo.extend(self.m.attr(node, "AXChildren") or [])
        if best is None:
            return False
        return self.m.perform(best, "AXScrollToVisible")

    def _screen(self, x: float, y: float) -> tuple[float, float]:
        w = self.win or self.window()
        return w["x"] + x, w["y"] + y

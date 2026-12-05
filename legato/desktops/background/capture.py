"""What background mode sees: its window's pixels, and the window's text from its Accessibility tree (`read`)."""
from __future__ import annotations

import hashlib
import time
from typing import Any

from legato.desktops.background.common import ROLE_NAMES, TEXT_ROLES, _quote, _str, _url
from legato.desktops.env import DesktopError
from legato.desktops.settle import _ScreenSample

# read(): the attributes of each element, short role names, and containers that get no line of their own
READ_ATTRS = ["AXRole", "AXSubrole", "AXTitle", "AXValue", "AXDescription", "AXPlaceholderValue", "AXEnabled", "AXFocused",
              "AXSelected", "AXChildren"]


QUIET_ROLES = {"AXGroup", "AXGenericElement", "AXSplitGroup", "AXScrollArea", "AXLayoutArea", "AXLayoutItem",
               "AXUnknown", "AXMatte", "AXGrowArea", "AXSplitter", "AXScrollBar", "AXValueIndicator"}


SKIP_ROLES = {"AXRuler", "AXRulerMarker"}           # read() leaves these out with all they hold (TextEdit's ruler)


class Capture:
    """BackgroundEnv's eyes: the window's screenshot and digest, and read()."""

    def _capture(self) -> tuple[dict, bytes]:
        w = self.window()
        try:
            return w, self._take(w)
        except RuntimeError:
            if any(v["id"] == w["id"] for v in self.m.windows()):
                raise
            w = self.window()                    # the window closed between the look and the capture: look again
            return w, self._take(w)

    def _take(self, w: dict) -> bytes:
        x0, y0, x1, y1 = w["x"], w["y"], w["x"] + w["w"], w["y"] + w["h"]
        # its sheets, popovers, menus and bubbles too: the app's other windows that overlap it and are not windows of
        # their own (a layer above, or a bubble in front of it)
        wins = self.m.windows()
        at = next((i for i, v in enumerate(wins) if v["id"] == w["id"]), len(wins))
        ids = [w["id"]] + [v["id"] for i, v in enumerate(wins)   # the window first (listed or not just now: a run
               if v["id"] != w["id"]                               # failed on an empty list), what's on top after
               and v["x"] < x1 and v["x"] + v["w"] > x0 and v["y"] < y1 and v["y"] + v["h"] > y0
               and (v["layer"] != 0 or (i < at and v["id"] in self._bubbles))]
        return self.m.capture(ids, (w["x"], w["y"], w["w"], w["h"]))

    def _png(self) -> bytes:
        return self._capture()[1]

    def _digest(self) -> _ScreenSample:
        w, png = self._capture()
        h = hashlib.blake2b(png, digest_size=16)
        h.update(repr((w["id"], w["x"], w["y"], w["w"], w["h"])).encode())
        return _ScreenSample(png, h.hexdigest())

    def read(self, max_chars: int = 8000, *, include_points: bool = False) -> str:
        """The window's text from its Accessibility tree: one line per element that says something, indented under
        what holds it, such as `- button "+1"` or `- text "Count: 1"`, with states in brackets ([focused],
        [disabled], [checked], [selected]). In a browser, the page only (its title and address first, the browser's
        own toolbar left out). At most `max_chars` characters, the note saying it was cut included."""
        window = self.window()
        win = self._ax_window()
        if win is None:
            raise DesktopError(f"{self.app}'s window has no Accessibility tree to read")
        page = self._find_role(win, "AXWebArea")
        root = page if page is not None else win
        a = self._attrs(root, ["AXTitle", "AXURL"])
        title = _str(a.get("AXTitle")) or _str(self.m.attr(win, "AXTitle")) or self.app
        head = f"{'page' if page is not None else 'window'} {_quote(title)}"
        if page is not None and (url := _url(a.get("AXURL"))):
            head += f" {url}"
        return self._outline(root, head, max(1, int(max_chars)), window=window if include_points else None)

    def _attrs(self, el: Any, names: list[str]) -> dict:
        if hasattr(self.m, "attrs"):
            return self.m.attrs(el, names)
        return {n: v for n in names if (v := self.m.attr(el, n)) is not None}

    def _find_role(self, root: Any, role: str, limit: int = 3000) -> Any:
        """The first element with `role` under `root`, breadth first (a browser's page is near the top)."""
        todo, seen = [root], 0
        while todo and seen < limit:
            node = todo.pop(0)
            seen += 1
            a = self._attrs(node, ["AXRole", "AXChildren"])
            if a.get("AXRole") == role:
                return node
            todo.extend(a.get("AXChildren") or [])
        return None

    def _outline(self, root: Any, head: str, max_chars: int, max_nodes: int = 6000, max_s: float = 8.0,
                 *, window: dict | None = None) -> str:
        lines, size, seen, cut, last = [head], len(head), 0, "", ""
        note = f"[cut at {max_chars} characters: ask for more with max_chars]"
        if len(note) * 3 > max_chars:
            note = "[cut]"
        end = time.monotonic() + max_s
        a = self._attrs(root, ["AXChildren"])
        todo = [(k, 0, "") for k in reversed(list(a.get("AXChildren") or []))]
        while todo:
            if seen >= max_nodes or time.monotonic() > end:
                cut = f"[stopped after {seen} elements]"
                break
            node, depth, above = todo.pop()
            seen += 1
            a = self._attrs(node, READ_ATTRS)
            role = str(a.get("AXRole") or "")
            if role in SKIP_ROLES:
                continue
            kids = list(a.get("AXChildren") or [])
            label = _str(a.get("AXTitle")) or _str(a.get("AXDescription"))
            value = a.get("AXValue")
            if role == "AXSecureTextField" or a.get("AXSubrole") == "AXSecureTextField":
                role, value, kids = "AXSecureTextField", None, []
            elif role == "AXStaticText":
                label, value = _str(value) or label, None
                if not label or label in (above, last):
                    continue                      # empty, or the text of what holds it or of the line before
            elif not label and kids and role not in QUIET_ROLES and len(kids) <= 8:
                texts = []
                for child in kids:
                    attrs = self._attrs(child, ["AXRole", "AXValue"])
                    if attrs.get("AXRole") != "AXStaticText":
                        break
                    if text := _str(attrs.get("AXValue")):
                        texts.append(text)
                else:                           # a heading or link containing only text
                    label, kids = " ".join(texts), []
            line = self._line(role, label, value, a, bool(kids))
            if line is None:                      # an element that says nothing: its children take its place
                todo.extend((k, depth, above) for k in reversed(kids))
                continue
            if window and role in ("AXButton", "AXLink", "AXCheckBox", "AXRadioButton", "AXPopUpButton",
                                   "AXTextField", "AXTextArea") and a.get("AXEnabled") is not False:
                frame = self.m.frame(node)
                if frame and frame[2] > 0 and frame[3] > 0:
                    x = round(frame[0] + frame[2] / 2 - window["x"])
                    y = round(frame[1] + frame[3] / 2 - window["y"])
                    if 0 <= x < window["w"] and 0 <= y < window["h"]:
                        line += f" [center x={x}, y={y}]"
            line = "  " * depth + line
            if size + len(line) + 1 + len(note) + 1 > max_chars:
                cut = note
                break
            lines.append(line)
            size += len(line) + 1
            last = label
            todo.extend((k, depth + 1, label) for k in reversed(kids))
        if len(lines) == 1 and not cut:
            lines.append("(no text: the window's Accessibility tree is empty; use a screenshot)")
        text = "\n".join(lines + ([cut] if cut else []))
        if len(text) > max_chars:                 # the first line alone is longer (a long address)
            text = text[:max_chars - 6] + "\n[cut]" if max_chars > 12 else text[:max_chars]
        return text

    @staticmethod
    def _line(role: str, label: str, value: Any, a: dict, kids: bool) -> str | None:
        """One element as `- role "label": value [states]`, or None when it says nothing: a container without a
        label, or an element with no label, value, state or children (an icon)."""
        if role in QUIET_ROLES and not label:
            return None
        name = ROLE_NAMES.get(role) or (role[2:].lower() if role.startswith("AX") else role.lower()) or "element"
        out = f"- {name}" + (f" {_quote(label)}" if label else "")
        states = []
        if role == "AXSecureTextField":
            pass                                  # a password contributes only its label and state
        elif role in TEXT_ROLES:
            out += f": {_quote(_str(value))}"
            if not _str(value) and _str(a.get("AXPlaceholderValue")):
                states.append(f"placeholder {_quote(_str(a.get('AXPlaceholderValue')))}")
        elif role in ("AXCheckBox", "AXRadioButton", "AXSwitch") and isinstance(value, (bool, int, float)):
            states.append("checked" if value else "not checked")
        elif role == "AXHeading":
            pass                                  # its value is its level
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            out += f": {value:g}"
        elif _str(value) and _str(value) != label:
            out += f": {_quote(_str(value))}"
        if a.get("AXFocused") is True:
            states.append("focused")
        if a.get("AXEnabled") is False:
            states.append("disabled")
        if a.get("AXSelected") is True:
            states.append("selected")
        if role != "AXSecureTextField" and not kids and not states and out == f"- {name}":
            return None
        return out + (f" [{', '.join(states)}]" if states else "")

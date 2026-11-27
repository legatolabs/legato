"""Edit controls in one existing native window without using the desktop's keyboard focus."""
from __future__ import annotations

import sys
import threading
import uuid
from collections import deque
from collections.abc import Callable
from typing import Any

from legato.background import MacApp
from legato.env import DesktopError, DesktopStartError


class MacControls(MacApp):
    """The Accessibility objects of an already running app. Opening this handle never launches it."""
    def __init__(self, pid: int):
        import ApplicationServices as AS
        from AppKit import NSRunningApplication
        if not AS.AXIsProcessTrusted():
            raise DesktopStartError("Grant Accessibility to the host running Legato")
        self.AS = AS
        self.system = AS.AXUIElementCreateSystemWide()
        if NSRunningApplication.runningApplicationWithProcessIdentifier_(pid) is None:
            raise DesktopStartError(f"No running app with PID {pid}")
        self.app = AS.AXUIElementCreateApplication(pid)

    def windows(self) -> list:
        return list(self.attr(self.app, "AXWindows") or [])

    def title(self, node: Any) -> str:
        return str(self.attr(node, "AXTitle") or "")

    def in_use(self, window: Any) -> bool:
        front = self.attr(self.system, "AXFocusedApplication")
        if front is None:
            # The system-wide read can fail (kAXErrorCannotComplete). Ask the app itself; unknown still means in use.
            frontmost = self.attr(self.app, "AXFrontmost")
            if frontmost is None:
                return True
            if not frontmost:
                return False
        elif front != self.app:
            return False
        focused = self.attr(self.app, "AXFocusedWindow")
        return focused is None or focused == window or self.attr(focused, "AXParent") == window

    def children(self, node: Any) -> list:
        return self.attr(node, "AXChildren") or []

    def editable(self, node: Any) -> bool:
        role = self.attr(node, "AXRole")
        return (role in ("AXTextField", "AXTextArea") and self.attr(node, "AXSubrole") != "AXSecureTextField"
                and self.attr(node, "AXEnabled") is not False and self.settable(node, "AXValue"))

    def button(self, node: Any) -> bool:
        return (self.attr(node, "AXRole") == "AXButton" and self.attr(node, "AXEnabled") is not False
                and "AXPress" in self.actions(node))

    def button_name(self, node: Any) -> str:
        return self.title(node) or str(self.attr(node, "AXDescription") or "")

    def press(self, node: Any) -> bool:
        return self.perform(node, "AXPress")

    def value(self, node: Any) -> str:
        value = self.attr(node, "AXValue")
        if not isinstance(value, str):
            raise DesktopError("The text control no longer exposes a string")
        return value

    def replace(self, node: Any, text: str) -> bool:
        return self.set(node, "AXValue", text)


class AtspiControls:
    """AT-SPI EditableText, addressed by (unique application bus name, object path)."""
    interface = "org.a11y.atspi."
    root = ("org.a11y.atspi.Registry", "/org/a11y/atspi/accessible/root")

    def __init__(self, pid: int):
        from jeepney.io.blocking import open_dbus_connection
        with open_dbus_connection() as session:
            address = self._call(session, ("org.a11y.Bus", "/org/a11y/bus"), "org.a11y.Bus", "GetAddress")[0]
        self.bus = open_dbus_connection(address)
        try:
            for app in self.children(self.root):
                endpoint = ("org.freedesktop.DBus", "/org/freedesktop/DBus")
                owner, = self._call(self.bus, endpoint, "org.freedesktop.DBus", "GetConnectionUnixProcessID",
                                    "s", (app[0],))
                if owner == pid:
                    self.app = app
                    break
            else:
                raise DesktopStartError(f"No accessible app with PID {pid} in this desktop session")
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        self.bus.close()

    @staticmethod
    def _call(bus, node, iface, method, sig=None, body=()):
        from jeepney import DBusAddress, new_method_call, MessageType
        address = DBusAddress(node[1], bus_name=node[0], interface=iface)
        reply = bus.send_and_get_reply(new_method_call(address, method, sig, body), timeout=4)
        if reply.header.message_type == MessageType.error:
            raise DesktopError(f"Accessibility {method} failed: {reply.body}")
        return reply.body

    def children(self, node) -> list:
        return self._call(self.bus, node, self.interface + "Accessible", "GetChildren")[0]

    def windows(self) -> list:
        return self.children(self.app)

    def title(self, node) -> str:
        variant, = self._call(self.bus, node, "org.freedesktop.DBus.Properties", "Get", "ss",
                              (self.interface + "Accessible", "Name"))
        return variant[1]

    def _state(self, node, bit: int) -> bool:
        words, = self._call(self.bus, node, self.interface + "Accessible", "GetState")
        return bool(words[bit // 32] & (1 << (bit % 32)))

    def in_use(self, window) -> bool:
        return self._state(window, 1)  # ATSPI_STATE_ACTIVE

    def editable(self, node) -> bool:
        role, = self._call(self.bus, node, self.interface + "Accessible", "GetRoleName")
        if role not in ("text", "entry", "paragraph") or not self._state(node, 7):  # ATSPI_STATE_EDITABLE
            return False
        interfaces, = self._call(self.bus, node, self.interface + "Accessible", "GetInterfaces")
        return self.interface + "EditableText" in interfaces and self.interface + "Text" in interfaces

    def button(self, node) -> bool:
        role, = self._call(self.bus, node, self.interface + "Accessible", "GetRoleName")
        return role in ("button", "push button") and self._state(node, 8) and self._click_index(node) is not None

    def _click_index(self, node) -> int | None:
        actions, = self._call(self.bus, node, self.interface + "Action", "GetActions")
        return next((i for i, action in enumerate(actions) if action[0].casefold() in ("click", "press", "activate")), None)

    def button_name(self, node) -> str:
        return self.title(node)

    def press(self, node) -> bool:
        index = self._click_index(node)
        return index is not None and self._call(self.bus, node, self.interface + "Action",
                                                "DoAction", "i", (index,))[0]

    def value(self, node) -> str:
        return self._call(self.bus, node, self.interface + "Text", "GetText", "ii", (0, -1))[0]

    def replace(self, node, text: str) -> bool:
        return self._call(self.bus, node, self.interface + "EditableText", "SetTextContents", "s", (text,))[0]


class NativeWindow:
    """Pin an existing window once. Each field handle denotes one observed accessibility object."""
    def __init__(self, controls: MacControls | AtspiControls, title: str):
        self.controls = controls
        matches = [w for w in controls.windows() if controls.title(w) == title]
        if len(matches) != 1:
            raise DesktopStartError(f"Expected one open window named {title!r}, found {len(matches)}")
        self.window = matches[0]
        self._fields: dict[str, Any] = {}
        self._buttons: dict[str, Any] = {}
        self._lock = threading.Lock()

    def _matching(self, matches: Callable[[Any], bool]) -> list:
        if self.window not in self.controls.windows():
            raise DesktopError("The assigned window has closed")
        todo = deque([self.window])
        visited = set()
        found = []
        while todo:
            node = todo.popleft()
            if node in visited:
                continue
            visited.add(node)
            if len(visited) > 4000:
                raise DesktopError("Window accessibility tree exceeds the supported traversal limit")
            if matches(node):
                found.append(node)
            else:
                todo.extend(self.controls.children(node))
        return found

    def list_text_fields(self) -> list[dict[str, str]]:
        """List editable plain text with fresh field ids valid for this window."""
        with self._lock:
            fields = self._matching(self.controls.editable)
            self._fields = {uuid.uuid4().hex: node for node in fields}
            return [dict(field_id=key, name=self.controls.title(node), value=self.controls.value(node))
                    for key, node in self._fields.items()]

    def replace_field_text(self, field_id: str, expected: str, text: str) -> str:
        """Replace one entire text field if it still has the observed value. Verify it by reading it back."""
        with self._lock:
            node = self._fields.get(field_id)
            if node is None or node not in self._matching(self.controls.editable):
                raise DesktopError("The field handle is stale. List the window's text fields again.")
            if self.controls.value(node) != expected:
                raise DesktopError("The field has changed since it was read")
            if self.controls.in_use(self.window):
                raise DesktopError("The assigned window is active. Input belongs to its user.")
            if not self.controls.replace(node, text):
                raise DesktopError("The app did not confirm the text edit. Re-read before retrying.")
            if self.controls.value(node) != text:
                raise DesktopError("The app did not return the requested text. Re-read before retrying.")
            if self.controls.in_use(self.window):
                raise DesktopError("Text was updated, but the window became active. Stop and re-read before retrying.")
            return text

    def list_buttons(self) -> list[dict[str, str]]:
        """List enabled window buttons with a direct accessibility press action."""
        with self._lock:
            self._buttons = {uuid.uuid4().hex: node for node in self._matching(self.controls.button)}
            return [dict(button_id=key, name=self.controls.button_name(node)) for key, node in self._buttons.items()]

    def press_button(self, button_id: str, expected_name: str) -> str:
        """Invoke one named button directly. Acknowledgement means the app accepted the press."""
        with self._lock:
            node = self._buttons.pop(button_id, None)
            if node is None or node not in self._matching(self.controls.button):
                raise DesktopError("The button handle is stale. List the window's buttons again.")
            if not expected_name or self.controls.button_name(node) != expected_name:
                raise DesktopError("The button has no matching accessible name")
            if self.controls.in_use(self.window):
                raise DesktopError("The assigned window is active. Input belongs to its user.")
            if not self.controls.press(node):
                raise DesktopError("The app did not confirm the button press. Check the result before retrying.")
            if self.controls.in_use(self.window):
                raise DesktopError("The app accepted the press and its window became active. Check the result.")
            return f"The app accepted the press of {expected_name!r}."


def serve(pid: int, title: str) -> None:
    from legato.mcp_server import _Server, _said
    if sys.platform not in ("darwin", "linux"):
        raise DesktopStartError("Native text control requires macOS or an AT-SPI desktop")
    controls = MacControls(pid) if sys.platform == "darwin" else AtspiControls(pid)
    try:
        window = NativeWindow(controls, title)
        srv = _Server("legato", instructions=(
            "You can edit fields and press named buttons in one assigned native window. List fields for "
            "their current values and handles. Each edit replaces the complete value. Preserve text the user "
            "asked to keep. Verify the outcome of a button press in the app or on disk."))
        srv.tool()(_said(window.list_text_fields))
        srv.tool()(_said(window.replace_field_text))
        srv.tool()(_said(window.list_buttons))
        srv.tool()(_said(window.press_button))
        srv.run()
    finally:
        if isinstance(controls, AtspiControls):
            controls.close()

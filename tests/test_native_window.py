from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from legato.env import DesktopError, DesktopStartError
from legato.native_window import MacControls, NativeWindow


class Controls:
    def __init__(self):
        self.tree = {"first": ["a"], "second": ["b"], "foreground": ["c"]}
        self.values = {"a": "old", "b": "old", "c": "personal"}
        self.active = "foreground"

    def windows(self): return list(self.tree)
    def title(self, node): return node
    def children(self, node): return self.tree.get(node, [])
    def editable(self, node): return node in self.values
    def value(self, node): return self.values[node]
    def in_use(self, win): return win == self.active

    def replace(self, node, text):
        self.values[node] = text
        return True


def test_independent_native_edits_and_active_window():
    controls = Controls()
    barrier = Barrier(2, timeout=5)

    def edit(title):
        window = NativeWindow(controls, title)
        field, = window.list_text_fields()
        barrier.wait()
        return window.replace_field_text(field["field_id"], "old", title)

    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(edit, ("first", "second"))) == ["first", "second"]
    personal = NativeWindow(controls, "foreground")
    field, = personal.list_text_fields()
    with pytest.raises(DesktopError, match="active"):
        personal.replace_field_text(field["field_id"], "personal", "overwrite")
    assert controls.values == {"a": "first", "b": "second", "c": "personal"}


@pytest.mark.parametrize(("frontmost", "focused", "expected"), [
    (None, "other", True),
    (False, None, False),
    (True, None, True),
    (True, "target", True),
    (True, "sheet", True),
    (True, "other", False),
])
def test_mac_focus_when_system_wide_read_fails(frontmost, focused, expected):
    ctl = MacControls.__new__(MacControls)
    ctl.system, ctl.app = "system", "app"
    attrs = {("app", "AXFrontmost"): frontmost, ("app", "AXFocusedWindow"): focused,
             ("sheet", "AXParent"): "target"}
    ctl.attr = lambda node, key: attrs.get((node, key))
    assert ctl.in_use("target") is expected


def test_stale_and_reparented_text_field():
    controls = Controls()
    win = NativeWindow(controls, "first")
    field, = win.list_text_fields()
    handle = field["field_id"]
    controls.values["a"] = "newer"
    with pytest.raises(DesktopError, match="changed"):
        win.replace_field_text(handle, "old", "overwrite")
    controls.tree["first"].clear()
    controls.tree["second"].append("a")
    with pytest.raises(DesktopError, match="stale"):
        win.replace_field_text(handle, "newer", "overwrite")
    del controls.tree["first"]
    with pytest.raises(DesktopError, match="closed"):
        win.list_text_fields()
    assert controls.values["a"] == "newer"


def test_ambiguous_native_window_title():
    controls = Controls()
    controls.title = lambda _: "Untitled"
    with pytest.raises(DesktopStartError, match="found 3"):
        NativeWindow(controls, "Untitled")


def test_native_edit_checks_readback_and_unexpected_activation():
    controls = Controls()
    win = NativeWindow(controls, "first")
    field = win.list_text_fields()[0]["field_id"]
    controls.replace = lambda node, text: True
    with pytest.raises(DesktopError, match="did not return"):
        win.replace_field_text(field, "old", "new")

    def activates(node, text):
        controls.values[node] = text
        controls.active = "first"
        return True

    controls.replace = activates
    with pytest.raises(DesktopError, match="Text was updated"):
        win.replace_field_text(field, "old", "new")
    assert controls.values["a"] == "new"


def test_named_button_is_window_scoped_and_single_use():
    ctl = Controls()
    ctl.tree["first"].append("save-first")
    ctl.tree["second"].append("save-second")
    ctl.button = lambda n: n.startswith("save-")
    ctl.button_name = lambda n: "Save"
    pressed = []
    ctl.press = lambda n: pressed.append(n) is None
    win = NativeWindow(ctl, "first")
    b, = win.list_buttons()
    with pytest.raises(DesktopError, match="matching accessible name"):
        win.press_button(b["button_id"], "Print")
    b, = win.list_buttons()
    win.press_button(b["button_id"], "Save")
    with pytest.raises(DesktopError, match="stale"):
        win.press_button(b["button_id"], "Save")
    assert pressed == ["save-first"]


def test_atspi_localized_click_capitalization():
    from legato.native_window import AtspiControls
    ctl = AtspiControls.__new__(AtspiControls)
    ctl.bus = object()
    ctl._call = lambda *args: ([("Click", "Clicks the button", "")],)
    assert ctl._click_index(object()) == 0

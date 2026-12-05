"""legato.x11input: Linux input through XTEST, checked against a fake display (no X server needed)."""
import types

import pytest

pytest.importorskip("Xlib")
from Xlib import X, XK  # noqa: E402

from legato.desktops import x11input  # noqa: E402


class FakeDisplay:
    """A US keymap where < is its own key (as on Xvfb and many PCs: the 102nd key), not Shift+comma."""
    def __init__(self):
        self.keymap = {}                       # keycode -> (plain, shifted) keysyms
        code = 10
        for plain, shifted in [("a", "A"), ("b", "B"), ("1", "exclam"), ("comma", "less"), ("period", "greater"),
                               ("Return", None), ("Control_L", None), ("Shift_L", None), ("space", None)]:
            self.keymap[code] = (XK.string_to_keysym(plain), XK.string_to_keysym(shifted) if shifted else 0)
            code += 1
        self.keymap[94] = (XK.string_to_keysym("less"), XK.string_to_keysym("greater"))
        self.pointer = (500, 400)

    def keysym_to_keycode(self, sym):
        hits = [c for c, pair in sorted(self.keymap.items(), reverse=True) if sym in pair]
        return hits[0] if hits else 0            # the highest code, as X often returns the 102nd key for <

    def keycode_to_keysym(self, code, index):
        return self.keymap.get(code, (0, 0))[index]

    def has_extension(self, name):
        return name == "XTEST"

    def sync(self):
        pass

    def screen(self):
        d = self
        return types.SimpleNamespace(width_in_pixels=1600, height_in_pixels=900, root=types.SimpleNamespace(
            query_pointer=lambda: types.SimpleNamespace(root_x=d.pointer[0], root_y=d.pointer[1])))


@pytest.fixture()
def gui(monkeypatch):
    sent = []
    d = FakeDisplay()

    def fake(display, kind, detail=0, **kw):
        sent.append((kind, detail, kw.get("x"), kw.get("y")))
        if kind == X.MotionNotify:
            d.pointer = (kw["x"], kw["y"])
    monkeypatch.setattr("Xlib.ext.xtest.fake_input", fake)
    g = x11input.X11Input(display=d)
    g.PAUSE = 0
    return g, sent, d


def keys(sent):
    return [(("down" if k == X.KeyPress else "up"), c) for k, c, *_ in sent if k in (X.KeyPress, X.KeyRelease)]


def test_shift_comes_from_the_keymap_not_a_us_rule(gui):
    g, sent, d = gui
    g.write("<A>")
    shift = d.keysym_to_keycode(XK.string_to_keysym("Shift_L"))
    lt = g._code("<")
    # < is its own key here: no Shift; A and > are shifted symbols: Shift around them
    assert keys(sent) == [("down", lt), ("up", lt),
                          ("down", shift), ("down", g._code("A")), ("up", shift), ("up", g._code("A")),
                          ("down", shift), ("down", g._code(">")), ("up", shift), ("up", g._code(">"))]


def test_named_keys_hotkeys_and_unknown_characters(gui):
    g, sent, _ = gui
    g.hotkey("ctrl", "a")
    g.press("enter")
    g.write("é")                                   # no key for it on this keymap: skipped, as pyautogui does
    ctrl, a, ret = g._code("ctrl"), g._code("a"), g._code("enter")
    assert keys(sent) == [("down", ctrl), ("down", a), ("up", a), ("up", ctrl), ("down", ret), ("up", ret)]


def test_mouse_buttons_scroll_and_drag(gui):
    g, sent, _ = gui
    g.click(10, 20)
    g.rightClick(30, 40)
    g.doubleClick(50, 60)
    g.scroll(2)
    g.scroll(-1)
    g.hscroll(1)
    g.hscroll(-1)
    presses = [b for k, b, *_ in sent if k == X.ButtonPress]
    assert presses == [1, 3, 1, 1, 4, 4, 5, 7, 6]
    sent.clear()
    g.dragTo(200, 100, duration=0.05)
    assert sent[0][0] == X.ButtonPress and sent[-1][0] == X.ButtonRelease
    assert [s for s in sent if s[0] == X.MotionNotify][-1][2:] == (200, 100)


def test_a_corner_stops_it(gui):
    g, sent, d = gui
    d.pointer = (0, 899)
    with pytest.raises(x11input.FailSafeException):
        g.click(5, 5)
    assert not sent
    g.FAILSAFE = False
    g.click(5, 5)
    assert sent

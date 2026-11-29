"""A seat: several app windows on one virtual display, one screenshot, input sent to the right window. Without
WindowServer: the displays and the apps are fakes, one fake app for each app name."""
import io
import os
from types import SimpleNamespace

import pytest
from PIL import Image

from legato import Action, DesktopError, DesktopStartError, safety
from legato import display_helper as dh
from legato import virtual_display as vd
from test_background import Browser, El
from test_virtual_display import Display, fake_app

pytestmark = pytest.mark.skipif(os.name == "nt", reason="macOS input locking uses flock")
NEW = {"Safari": "New Window", "TextEdit": "New", "Notes": "New Note"}     # Notes has no window of its own to give


class App(Browser):
    """One app: its windows can be resized, each has a button, and typed keys are kept with the window that had
    the keyboard."""

    def __init__(self, name, number):
        super().__init__(new=NEW[name])
        self.name, self.pid, self.shade = name, 42 + number, 60 + 60 * number
        self.resizable = True
        self.first = 100 * (1 + number)
        self.typed, self.asked = [], []

    def perform(self, el, action):
        listed, made = list(self.app.extra["AXWindows"]), len(self.made)
        done = super().perform(el, action)
        if len(self.made) > made:                              # File > New: a window with a button in it
            self.wins[0]["id"] = self.first + made
            group = El("AXGroup", self.made[-1])
            button = El("AXButton", group, actions=["AXPress"], title=f"{self.name} button")
            button.extra = {"AXWindow": self.made[-1]}
            self.made[-1].button = button
        else:                                                  # a closed window is no longer listed
            for i in reversed(range(len(listed))):
                if listed[i] not in self.app.extra["AXWindows"]:
                    del self.wins[i]
        return done

    def key(self, code, flags=0, char=None):
        self.typed.append((self.app.extra["AXFocusedWindow"], char))

    def element_at(self, x, y):
        """The button of the app's front window at that point, as the app's own hit test answers."""
        self.asked.append((x, y))
        for w, el in zip(self.wins, self.app.extra["AXWindows"]):
            if w["x"] <= x < w["x"] + w["w"] and w["y"] <= y < w["y"] + w["h"]:
                return getattr(el, "button", None)
        return None

    def text(self, win):
        return "".join(char for el, char in self.typed if el is win and char)       # a key such as Tab has none


@pytest.fixture
def desk(monkeypatch, tmp_path):
    import legato.background as bg
    folder = tmp_path / "windows"
    monkeypatch.setattr(bg, "_windows_dir", lambda: folder)
    monkeypatch.setattr(vd, "_windows_dir", lambda: folder)
    monkeypatch.setattr(vd, "sys", SimpleNamespace(platform="darwin"))
    displays, apps = [], {}

    def create(width, height):
        displays.append(Display(2000 * (1 + len(displays)), width, height))
        return displays[-1]

    def app(name, *args, **kw):
        if name not in apps:
            apps[name] = App(name, len(apps))
        return fake_app(apps[name])()

    monkeypatch.setattr(vd, "_VirtualMacApp", app)
    monkeypatch.setattr(dh, "_Display", create)
    monkeypatch.setattr(vd, "_POOL", vd._Pool())
    return apps, displays


def seat(**kw):
    return vd.Seat(fixed_wait_s=0, confirm=None, **kw)


def pixel(obs, x, y):
    return Image.open(io.BytesIO(obs.screenshot)).convert("RGB").getpixel((x, y))


def test_a_seat_puts_windows_of_different_apps_side_by_side_on_one_display_in_one_screenshot(desk):
    apps, displays = desk
    s = seat()
    assert s.describe() == "a 1280x800 virtual display of its own with no window yet"
    blank = s.observe()
    assert (blank.width, blank.height) == (1280, 800) and pixel(blank, 640, 400) == vd.Seat.BACKGROUND
    assert s.open("Safari") == 1
    assert s.layout() == [{"window": 1, "app": "Safari", "x": 16, "y": 40, "width": 1248, "height": 736,
                           "active": True}]
    assert s.open("TextEdit") == 2
    assert len(displays) == 1 and vd.display_counts() == {"created": 1, "removed": 0, "connected": 1, "in_use": 1}
    assert s.layout() == [
        {"window": 1, "app": "Safari", "x": 16, "y": 40, "width": 620, "height": 736, "active": False},
        {"window": 2, "app": "TextEdit", "x": 644, "y": 40, "width": 620, "height": 736, "active": True}]
    # each app's window is on the display itself, in screen points
    assert (apps["Safari"].wins[0]["x"], apps["TextEdit"].wins[0]["x"]) == (2016, 2644)
    obs = s.observe()
    assert (obs.width, obs.height) == (1280, 800)
    safari, textedit = (apps["Safari"].shade, 0, 0), (apps["TextEdit"].shade, 0, 0)
    assert pixel(obs, 17, 41) == safari and pixel(obs, 635, 775) == safari
    assert pixel(obs, 644, 40) == textedit and pixel(obs, 1263, 775) == textedit
    assert pixel(obs, 638, 400) == vd.Seat.BACKGROUND and pixel(obs, 5, 5) == vd.Seat.BACKGROUND
    assert pixel(obs, 642, 400) == vd.Seat.OUTLINE and pixel(obs, 14, 400) == vd.Seat.BACKGROUND   # 2 is active
    assert s.describe() == ("a 1280x800 virtual display of its own with window 1: Safari at (16, 40), 620x736; "
                            "window 2: TextEdit at (644, 40), 620x736, active")
    s.close()
    assert apps["Safari"].person not in apps["Safari"].closed


def test_a_click_goes_to_the_window_under_it_at_that_windows_own_point(desk):
    apps, _ = desk
    s = seat()
    s.open("Safari")
    s.open("TextEdit")
    safari, textedit = apps["Safari"], apps["TextEdit"]
    del safari.asked[:], textedit.asked[:]
    obs = s.act(Action("click", 700, 300))                     # in TextEdit's window, 56 from its left edge
    assert textedit.asked == [(2700, 100)] and safari.asked == []          # the display is at (2000, -200)
    assert (textedit.made[0].button, "AXPress") in textedit.performed
    assert (safari.made[0].button, "AXPress") not in safari.performed
    assert (obs.width, obs.height) == (1280, 800) and s.last["window"] == 2
    del textedit.asked[:]
    s.act(Action("click", 100, 700))
    assert safari.asked == [(2100, 500)] and textedit.asked == []
    assert (safari.made[0].button, "AXPress") in safari.performed
    for x, y in ((640, 400), (5, 5), (700, 20), (1270, 400)):  # the gap, a corner, above and beside the windows
        with pytest.raises(safety.Unavailable, match="no window is at"):
            s.act(Action("click", x, y))
    with pytest.raises(safety.Unavailable, match="start and end in one window"):
        s.act(Action("drag", 100, 300, 700, 300))
    assert safari.asked == [(2100, 500)] and textedit.asked == []          # none of those reached an app
    s.close()


def test_keys_go_to_the_window_clicked_last_also_between_two_windows_of_one_app(desk):
    apps, _ = desk
    s = seat(width=1920, height=1080)
    one, two, doc = s.open("Safari"), s.open("Safari"), s.open("TextEdit")
    safari, textedit = apps["Safari"], apps["TextEdit"]
    first, second = safari.made
    assert s.active == doc == 3
    s.act(Action("type", text="c"))                            # the window opened last has the keyboard
    s.act(Action("click", 100, 300))
    assert s.active == one
    s.act(Action("type", text="aa"))
    s.act(Action("click", 800, 300))
    assert s.active == two
    s.act(Action("type", text="b"))
    s.act(Action("key", keys="Tab"))
    s.act(Action("click", 100, 300))
    s.act(Action("type", text="a"))
    assert safari.text(first) == "aaa" and safari.text(second) == "b" and textedit.text(textedit.made[0]) == "c"
    assert [el for el, _ in safari.typed] == [first, first, second, second, first]
    obs = s.observe()                                          # the outline follows the active window
    left = s.layout()[0]
    assert left["active"] and pixel(obs, left["x"] - 2, 500) == vd.Seat.OUTLINE
    assert pixel(obs, s.layout()[2]["x"] - 2, 500) == vd.Seat.BACKGROUND
    s.close()


def test_a_window_whose_app_is_in_front_is_paused_and_the_other_windows_go_on(desk):
    apps, _ = desk
    s = seat()
    s.open("Safari")
    s.open("TextEdit")
    apps["Safari"].front = apps["Safari"].pid                  # the person switched to Safari
    with pytest.raises(safety.Unavailable, match="Safari is in front"):
        s.act(Action("click", 100, 300))
    assert s.active == 1                                       # the click still chose the window, as on any desktop
    s.act(Action("click", 700, 300))
    s.act(Action("type", text="x"))
    assert apps["TextEdit"].text(apps["TextEdit"].made[0]) == "x" and apps["Safari"].typed == []
    with pytest.raises(DesktopStartError, match="Switch to a different app"):
        s.open("Safari")
    assert [v["width"] for v in s.layout()] == [620, 620]      # and the windows are as they were
    s.close()


def test_closing_a_window_gives_its_room_to_the_others_and_the_keyboard_to_the_one_before(desk):
    apps, displays = desk
    s = seat()
    s.open("Safari")
    s.open("TextEdit")
    s.open("Safari")
    assert [v["width"] for v in s.layout()] == [410, 410, 410] and s.active == 3
    s.close_window(3)
    first, third = apps["Safari"].made
    assert third in apps["Safari"].closed and first not in apps["Safari"].closed
    assert [(v["window"], v["x"], v["width"], v["active"]) for v in s.layout()] == [(1, 16, 620, False),
                                                                                   (2, 644, 620, True)]
    s.act(Action("type", text="t"))
    assert apps["TextEdit"].text(apps["TextEdit"].made[0]) == "t"
    s.close_window(1)
    assert s.layout() == [{"window": 2, "app": "TextEdit", "x": 16, "y": 40, "width": 1248, "height": 736,
                           "active": True}]
    with pytest.raises(DesktopError, match=r"no window 1 \(its windows: 2\)"):
        s.close_window(1)
    assert s.open("Safari") == 4                               # a number is never given twice
    document = apps["TextEdit"].made[0]
    s.close_window(2)
    assert document in apps["TextEdit"].app.extra["AXWindows"]  # a document stays open in its app
    assert [v["window"] for v in s.layout()] == [4] and len(displays) == 1
    s.close()


def test_a_window_that_does_not_open_leaves_the_seat_as_it_was(desk):
    apps, displays = desk
    s = seat()
    s.open("Safari")
    with pytest.raises(DesktopStartError, match="Notes did not create a new agent window"):
        s.open("Notes")
    assert s.layout() == [{"window": 1, "app": "Safari", "x": 16, "y": 40, "width": 1248, "height": 736,
                           "active": True}]
    assert vd.display_counts()["in_use"] == 1 and displays[0].handle is not None
    s.act(Action("type", text="ok"))
    assert apps["Safari"].text(apps["Safari"].made[0]) == "ok"
    narrow = seat(width=640, height=480)
    narrow.open("Safari")
    with pytest.raises(DesktopStartError, match="no room for 3 windows"):
        narrow.open("Safari")
        narrow.open("Safari")
    assert [v["width"] for v in narrow.layout()] == [300, 300]
    narrow.close()
    s.close()


def test_closing_a_seat_closes_its_windows_and_keeps_its_display_for_the_next_one(desk):
    apps, displays = desk
    s = seat()
    s.open("Safari")
    s.open("TextEdit")
    s.close()
    s.close()
    assert apps["Safari"].made[0] in apps["Safari"].closed and apps["Safari"].person not in apps["Safari"].closed
    assert displays[0].handle is not None
    assert vd.display_counts() == {"created": 1, "removed": 0, "connected": 1, "in_use": 0}
    with pytest.raises(DesktopError, match="closed"):
        s.act(Action("type", text="x"))
    with pytest.raises(DesktopError, match="closed"):
        s.open("Safari")
    again = seat()
    assert again.display is displays[0] and len(displays) == 1
    s.close()                                                  # a late close of the old seat takes nothing from it
    assert vd.display_counts()["in_use"] == 1
    again.open("Safari")
    assert again.layout()[0]["width"] == 1248
    again.close()
    assert vd.release_displays() == (1, 0) and displays[0].handle is None


def test_two_seats_have_a_display_each_and_the_same_point_reaches_each_ones_own_window(desk):
    apps, displays = desk
    a, b = seat(), seat()
    a.open("Safari")
    b.open("Safari")
    b.open("TextEdit")
    assert a.display is not b.display and len(displays) == 2
    safari = apps["Safari"]
    mine, theirs = safari.made
    a.act(Action("click", 100, 300))
    a.act(Action("type", text="a"))
    b.act(Action("click", 100, 300))
    b.act(Action("type", text="b"))
    assert safari.asked[-2:] == [(2100, 100), (4100, 100)]     # the same seat point, on each seat's own display
    assert safari.text(mine) == "a" and safari.text(theirs) == "b"
    a.close()
    assert theirs not in safari.closed
    b.act(Action("type", text="b"))
    assert safari.text(theirs) == "bb"
    b.close()
    assert vd.display_counts() == {"created": 2, "removed": 0, "connected": 2, "in_use": 0}


def test_reading_a_seat_gives_each_windows_text_under_its_name_the_active_one_first(desk):
    apps, _ = desk
    s = seat()
    s.open("Safari")
    s.open("TextEdit")
    El("AXStaticText", apps["Safari"].made[0], value="from the page")
    El("AXStaticText", apps["TextEdit"].made[0], value="from the document")
    said = s.read()
    assert said.index("window 2: TextEdit [active]") < said.index("from the document") \
        < said.index("window 1: Safari") < said.index("from the page")
    assert len(s.read(max_chars=60)) <= 60
    assert seat().read() == "this desktop has no window yet"
    s.close()


def test_mcp_gives_each_desktop_a_seat_that_windows_are_added_to_and_closed_on(desk):
    import asyncio
    from legato.agent import desktop_kind
    from legato.mcp_server import build_server

    apps, displays = desk
    made = []

    def make(width, height):
        made.append(seat(width=width, height=height))
        return made[-1]

    server = build_server(seat=make)

    def text(reply):
        return reply.content[0].text

    async def run():
        names = {t.name for t in await server.list_tools()}
        assert {"desktop_open_window", "desktop_close_window", "desktop_release_displays"} <= names
        opened = await server.call_tool("desktop_open", {"app": "Safari"})
        did = text(opened).split()[1]
        assert "(1280x800): a 1280x800 virtual display of its own with window 1: Safari at (16, 40), 1248x736" \
            in text(opened)
        out = getattr(opened, "structuredContent", None) or getattr(opened, "structured_content", None)
        assert out == {"desktop_id": did, "width": 1280, "height": 800, "started": "Safari", "start_error": None}
        added = await server.call_tool("desktop_open_window", {"desktop_id": did, "app": "TextEdit"})
        assert text(added).startswith("opened window 2: ") and "window 2: TextEdit at (644, 40), 620x736, active" \
            in text(added)
        await server.call_tool("desktop_act", {"desktop_id": did, "action": "click", "x": 100, "y": 300})
        await server.call_tool("desktop_act", {"desktop_id": did, "action": "type", "text": "s"})
        await server.call_tool("desktop_act", {"desktop_id": did, "action": "click", "x": 700, "y": 300})
        await server.call_tool("desktop_act", {"desktop_id": did, "action": "type", "text": "t"})
        assert apps["Safari"].text(apps["Safari"].made[0]) == "s"
        assert apps["TextEdit"].text(apps["TextEdit"].made[0]) == "t"
        with pytest.raises(Exception, match=r"this desktop can't do that \(no window is at \(640, 400\)"):
            await server.call_tool("desktop_act", {"desktop_id": did, "action": "click", "x": 640, "y": 400})
        with pytest.raises(Exception, match="desktop_open_window failed: Notes did not create a new agent window"):
            await server.call_tool("desktop_open_window", {"desktop_id": did, "app": "Notes"})
        read = await server.call_tool("desktop_read", {"desktop_id": did})
        assert "window 2: TextEdit [active]" in text(read) and "window 1: Safari" in text(read)
        closed = await server.call_tool("desktop_close_window", {"desktop_id": did, "window": 1})
        assert "closed window 1" in text(closed) and "window 2: TextEdit at (16, 40), 1248x736, active" in text(closed)
        empty = await server.call_tool("desktop_open", {"width": 900, "height": 600})      # no app: an empty desktop
        assert "(900x600): a 900x600 virtual display of its own with no window yet" in text(empty)
        assert len(displays) == 2 and desktop_kind(made[0]) == "mac-background"
        said = await server.call_tool("desktop_release_displays", {})
        assert text(said).startswith("disconnected 0 virtual displays; 2 still in use")
        await server.call_tool("desktop_close", {"desktop_id": did})
        assert vd.display_counts() == {"created": 2, "removed": 0, "connected": 2, "in_use": 1}

    asyncio.run(run())
    server.close_left()                                        # the client went with a desktop open
    assert vd.display_counts()["in_use"] == 0 and apps["Safari"].person not in apps["Safari"].closed

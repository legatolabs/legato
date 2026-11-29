"""Virtual display ownership, input routing and teardown without WindowServer."""
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
import time
import os

import pytest

from legato import Action, DesktopError, DesktopStartError, safety
from legato import display_helper as dh
from legato import virtual_display as vd
from test_background import Browser


pytestmark = pytest.mark.skipif(os.name == "nt", reason="macOS input locking uses flock")


class Display:
    def __init__(self, x, width, height):
        self.handle = object()
        self.rect = (x, -200, width, height)

    def bounds(self):
        return self.rect if self.handle is not None else None

    def close(self):
        self.handle = None


def fake_app(state):
    """The fake of `_VirtualMacApp` over one fake app's state (tests/display_client.py uses it too)."""
    class App:
        # One AX application handle per agent. Kernel window/focus state is shared.
        def __getattr__(self, name):
            return getattr(state, name)

        def active(self):                                        # like the real one: no answer counts as in front
            return bool(getattr(state, "starting", 0)) or state.front == state.pid

        def front_app(self):
            return state.front

        def attr(self, el, name):
            if el == state.app and name == "AXFrontmost":
                if getattr(state, "starting", 0):                # just launched: no answer yet
                    state.starting -= 1
                    return None
                return self.active()
            return state.attr(el, name)

        def position(self, el, frame):
            w = state.wins[state.app.extra["AXWindows"].index(el)]
            w["x"], w["y"] = frame[0], frame[1]
            if getattr(state, "resizable", False):               # most fakes keep their size, like a fixed-size window
                w["w"], w["h"] = frame[2], frame[3]
            el.frame = w["x"], w["y"], w["w"], w["h"]

        def set(self, el, name, value):
            if name == "AXMain" and not getattr(state, "no_main", False):
                state.app.extra["AXFocusedWindow"] = el
            return state.set(el, name, value)
    return App


@pytest.fixture
def mac(monkeypatch, tmp_path):
    import legato.background as bg
    folder = tmp_path / "windows"
    monkeypatch.setattr(bg, "_windows_dir", lambda: folder)
    monkeypatch.setattr(vd, "_windows_dir", lambda: folder)
    monkeypatch.setattr(vd, "sys", SimpleNamespace(platform="darwin"))
    displays = []
    state = Browser()
    App = fake_app(state)

    def create(width, height):
        display = Display(2000 * (1 + len(displays)), width, height)
        displays.append(display)
        return display

    monkeypatch.setattr(vd, "_VirtualMacApp", lambda *args, **kw: App())
    monkeypatch.setattr(dh, "_Display", create)
    monkeypatch.setattr(vd, "_POOL", vd._Pool())           # displays of this process's own, and none kept
    return state, displays


def test_parallel_input_stays_in_its_window(mac):
    from contextlib import ExitStack
    state, displays = mac
    typed = {}

    def key(code, flags=0, char=None):
        time.sleep(0.005)
        win = state.app.extra["AXFocusedWindow"]
        typed[win] = typed.get(win, "") + char

    state.key = key
    with ExitStack() as stack:
        one = vd.VirtualDisplayEnv("Safari", fixed_wait_s=0)
        stack.callback(one.close)
        two = vd.VirtualDisplayEnv("Safari", fixed_wait_s=0)
        stack.callback(two.close)
        assert one.window()["id"] != two.window()["id"]
        with ThreadPoolExecutor(2) as pool:
            tasks = [pool.submit(env.act, Action("type", text=text))
                     for env, text in [(one, "first"), (two, "second")]]
            for result in tasks:
                assert result.result().width == 400
        assert typed == {one.m.target: "first", two.m.target: "second"}
        state.front = state.pid
        with pytest.raises(safety.Unavailable, match="in front"):
            one.act(Action("type", text="x"))
        state.front = 999
        state.wins[0]["x"] = 0
        with pytest.raises(DesktopError, match="no longer"):
            two.observe()
        one.close()
        one.close()
        assert two.display.handle is not None
    assert len(displays) == 2 and all(d.handle is not None for d in displays)    # kept for the next desktops
    assert vd.release_displays() == (2, 0)
    assert all(d.handle is None for d in displays)
    assert state.person not in state.closed


def test_a_desktop_that_fails_to_start_gives_up_its_claim(mac):
    state, displays = mac
    state.new_window.title = "New Note"
    with pytest.raises(DesktopStartError, match="new agent window"):
        vd.VirtualDisplayEnv("Notes")
    assert state.closed == []
    assert vd.display_counts() == {"created": 1, "removed": 0, "connected": 1, "in_use": 0}
    state.new_window.title = "New Window"
    env = vd.VirtualDisplayEnv("Safari", fixed_wait_s=0)                 # the next one takes the same display
    assert env.display is displays[0] and len(displays) == 1
    env.close()


def test_ten_tasks_one_after_another_share_one_display_and_each_gets_a_new_window(mac):
    """Each desktop used to connect a display and disconnect it on close: a change to the whole Mac's screen
    layout, twice a task."""
    state, displays = mac
    seen, windows = [], []
    for _ in range(10):
        env = vd.VirtualDisplayEnv("Safari", fixed_wait_s=0)
        seen.append(env.display)
        windows.append(env.wid)
        assert vd.display_counts()["in_use"] == 1
        env.close()
        assert env.m.target in state.closed                               # the task's own window went with it
    assert len(displays) == 1 and all(d is displays[0] for d in seen)
    assert len(set(windows)) == 10
    assert displays[0].handle is not None
    assert vd.display_counts() == {"created": 1, "removed": 0, "connected": 1, "in_use": 0}
    assert state.person not in state.closed


def test_two_desktops_open_together_have_a_display_each_and_later_ones_reuse_both(mac):
    _, displays = mac
    one, two = vd.VirtualDisplayEnv("Safari", fixed_wait_s=0), vd.VirtualDisplayEnv("Safari", fixed_wait_s=0)
    assert one.display is not two.display and len(displays) == 2
    one.close()
    two.close()
    for _ in range(3):
        a, b = vd.VirtualDisplayEnv("Safari", fixed_wait_s=0), vd.VirtualDisplayEnv("Safari", fixed_wait_s=0)
        assert {id(a.display), id(b.display)} == {id(d) for d in displays} and a.wid != b.wid
        b.close()
        a.close()
    assert vd.display_counts() == {"created": 2, "removed": 0, "connected": 2, "in_use": 0}


def test_a_task_that_fails_part_way_gives_up_its_claim_when_it_is_closed(mac):
    state, displays = mac
    env = vd.VirtualDisplayEnv("Safari", fixed_wait_s=0)
    state.front = state.pid                                               # the person switched to the app
    with pytest.raises(safety.Unavailable, match="in front"):
        try:
            env.act(Action("type", text="x"))
        finally:
            env.close()
    state.front = 999
    assert vd.display_counts()["in_use"] == 0
    again = vd.VirtualDisplayEnv("Safari", fixed_wait_s=0)
    assert again.display is displays[0] and len(displays) == 1
    again.close()


def test_closing_twice_is_harmless_and_never_takes_the_display_from_its_next_desktop(mac):
    _, displays = mac
    first = vd.VirtualDisplayEnv("Safari", fixed_wait_s=0)
    first.close()
    first.close()
    second = vd.VirtualDisplayEnv("Safari", fixed_wait_s=0)
    assert second.display is displays[0]
    first.close()                                                         # a late close of the old desktop
    assert vd.display_counts()["in_use"] == 1
    assert vd._POOL.release(first.display, object()) is False              # nor a claim that was never given
    third = vd.VirtualDisplayEnv("Safari", fixed_wait_s=0)                # so this one cannot share second's display
    assert third.display is not second.display and len(displays) == 2
    assert vd.release_displays() == (0, 2)                                # none is free: nothing is disconnected
    second.close()
    third.close()
    assert vd.release_displays() == (2, 0)
    assert vd.release_displays() == (0, 0)
    assert all(d.handle is None for d in displays)
    assert vd.display_counts() == {"created": 2, "removed": 2, "connected": 0, "in_use": 0}


def test_a_document_left_by_the_last_task_stays_and_the_next_task_only_works_its_own_window(mac):
    from test_background import El
    state, displays = mac
    state.new_window.title = "New"                                        # a document app: close() leaves it open
    typed = []
    state.key = lambda code, flags=0, char=None: typed.append((state.app.extra["AXFocusedWindow"], char))
    first = vd.VirtualDisplayEnv("TextEdit", fixed_wait_s=0)
    left, left_id = first.m.target, first.wid
    first.close()
    assert left not in state.closed and left in state.app.extra["AXWindows"]
    env = vd.VirtualDisplayEnv("TextEdit", fixed_wait_s=0)
    try:
        assert env.display is displays[0] and len(displays) == 1          # same display, with the document still on it
        assert env.wid != left_id and env.m.target is not left
        # the document sits where the new window is, and the app's hit test answers with its text
        w = env.window()
        theirs = El("AXTextArea", left, value="the last task's text")
        theirs.extra = {"AXWindow": left}
        state.hits = [(w["x"], w["y"], w["x"] + w["w"], w["y"] + w["h"], theirs)]
        before = len(state.sets), len(state.performed)
        with pytest.raises(safety.Unavailable, match="could not be identified"):
            env.act(Action("click", 50, 50))
        assert not any(el in (left, theirs) for el, *_ in state.sets[before[0]:])
        assert not any(el in (left, theirs) for el, *_ in state.performed[before[1]:])
        state.main = state.app.extra["AXFocusedWindow"] = left            # the document is main and has the keyboard
        env.act(Action("type", text="mine"))
        assert typed and all(win is env.m.target for win, _ in typed)     # its own window was made main first
        assert theirs.value == "the last task's text"
        ids, _ = state.captures[-1]
        assert left_id not in ids and env.wid in ids                      # and the screenshot is its own window
    finally:
        env.close()
    assert left in state.app.extra["AXWindows"]


def test_a_free_display_of_another_size_is_replaced_not_added(mac):
    _, displays = mac
    vd.VirtualDisplayEnv("Safari", 900, 600, fixed_wait_s=0).close()
    env = vd.VirtualDisplayEnv("Safari", 1280, 800, fixed_wait_s=0)
    assert [d.rect[2:] for d in displays] == [(900, 600), (1280, 800)]
    assert displays[0].handle is None and env.display is displays[1]
    assert vd.display_counts() == {"created": 2, "removed": 1, "connected": 1, "in_use": 1}
    env.close()


def test_a_kept_display_that_disconnected_is_not_handed_out(mac):
    _, displays = mac
    vd.VirtualDisplayEnv("Safari", fixed_wait_s=0).close()
    displays[0].rect = None                                               # macOS dropped it (sleep, a display change)
    displays[0].bounds = lambda: None
    env = vd.VirtualDisplayEnv("Safari", fixed_wait_s=0)
    assert env.display is displays[1] and vd.display_counts()["connected"] == 1
    env.close()


def test_shutdown_disconnects_free_displays_at_once_and_held_ones_as_their_desktops_close(mac):
    _, displays = mac
    one, two = vd.VirtualDisplayEnv("Safari", fixed_wait_s=0), vd.VirtualDisplayEnv("Safari", fixed_wait_s=0)
    one.close()
    vd._POOL.shutdown()                                                   # what runs when the process ends
    assert one.display.handle is None and two.display.handle is not None
    two.close()
    assert two.display.handle is None
    assert vd.display_counts() == {"created": 2, "removed": 2, "connected": 0, "in_use": 0}


def test_user_in_app_prevents_allocation(mac):
    state, displays = mac
    state.front = state.pid
    with pytest.raises(DesktopStartError, match="Switch to a different app"):
        vd.VirtualDisplayEnv("Safari")
    assert displays == []


def test_an_app_that_has_just_started_is_given_time_to_answer_before_it_counts_as_in_front(mac, monkeypatch):
    """A desktop that had to start Safari asked whether it was in front before Safari answered Accessibility; no
    answer counts as in front, so it was refused with "Switch to a different app"."""
    state, displays = mac
    waits = []
    monkeypatch.setattr(vd, "_pump", waits.append)
    state.starting = 3
    env = vd.VirtualDisplayEnv("Safari", fixed_wait_s=0)
    assert len(waits) == 3 and len(displays) == 1
    env.close()
    state.starting = 10 ** 9                                              # it never answers: refused, and soon
    with pytest.raises(DesktopStartError, match="Switch to a different app"):
        vd.VirtualDisplayEnv("Safari", launch_s=0.05)
    assert vd.display_counts()["in_use"] == 0 and len(displays) == 1


def test_a_window_the_app_will_not_make_main_is_made_key_through_window_server(mac):
    """Safari left with no main window (told it was no longer active, then its key window closed) accepted AXMain
    on a new window and changed nothing: every action in every new seat stopped with "could not acquire keyboard
    focus"."""
    state, _ = mac
    state.no_main, made = True, []

    def make_key(wid):
        made.append(wid)
        state.app.extra["AXFocusedWindow"] = env.m.target
        return True

    state.server = SimpleNamespace(make_key=make_key)
    state.key = lambda code, flags=0, char=None: None
    env = vd.VirtualDisplayEnv("Safari", fixed_wait_s=0)
    try:
        state.app.extra["AXFocusedWindow"] = None
        env.act(Action("type", text="a"))
        assert made == [env.wid]
        state.app.extra["AXFocusedWindow"] = None
        state.server = SimpleNamespace(make_key=lambda wid: False)      # macOS without the call: refused as before
        with pytest.raises(safety.Unavailable, match="keyboard focus"):
            env.act(Action("type", text="b"))
    finally:
        env.close()


@pytest.fixture
def page(mac):
    """A seat showing a page whose lower half is a canvas: nothing in it that Accessibility can press."""
    from test_background import El
    state, _ = mac
    state.server = SimpleNamespace(make_key=lambda wid: True)
    state.moused = []
    state.mouse = lambda wid, steps: state.moused.append((wid, steps)) or True
    env = vd.VirtualDisplayEnv("Safari", fixed_wait_s=0)
    env.open_url("http://127.0.0.1:1/")
    w = env.window()
    web = next(el for el in env.m.target.children if el.role == "AXWebArea")
    web.frame = (w["x"], w["y"] + 50.0, w["w"], w["h"] - 50.0)
    canvas = El("AXGroup", web, frame=web.frame)
    bar = El("AXGroup", env.m.target, frame=(w["x"], w["y"], w["w"], 50.0))
    canvas.extra = bar.extra = {"AXWindow": env.m.target}
    state.hits = [(w["x"], w["y"], w["x"] + w["w"], w["y"] + 50.0, bar),
                  (w["x"], w["y"] + 50.0, w["x"] + w["w"], w["y"] + w["h"], canvas)]
    yield state, env, w
    env.close()


def test_a_click_on_a_canvas_in_a_page_is_a_mouse_press_sent_to_the_window(page):
    """A page element with nothing to press (a canvas, a map, a div that listens for the mouse) was refused: "can't
    be pressed, focused or selected in background mode"."""
    state, env, w = page
    env.act(Action("click", 120, 200))
    env.act(Action("double_click", 120, 200))
    at = (w["x"] + 120, w["y"] + 200)
    assert state.moused == [(env.wid, [("down", *at, 1), ("up", *at, 1)]),
                            (env.wid, [("down", *at, 1), ("up", *at, 1), ("down", *at, 2), ("up", *at, 2)])]


def test_the_mouse_is_only_sent_inside_the_page(page):
    # outside it a press could move, zoom or close the window, and a click with keys held is not sent at all
    state, env, _ = page
    with pytest.raises(safety.Unavailable, match="can't be pressed"):
        env.act(Action("click", 120, 20))
    with pytest.raises(safety.Unavailable, match="can't be pressed"):
        env.act(Action("click", 120, 200, keys="cmd"))
    with pytest.raises(safety.Unavailable, match="can't drag"):
        env.act(Action("drag", 120, 200, 120, 20))
    assert state.moused == []
    state.mouse = lambda wid, steps: False              # the events could not be sent: say so, do not pretend
    with pytest.raises(safety.Unavailable, match="can't be pressed"):
        env.act(Action("click", 120, 200))


def test_a_drag_in_a_page_is_one_press_moved_to_the_end_point(page):
    state, env, w = page
    env.act(Action("drag", 100, 100, 300, 200))
    (wid, steps), = state.moused
    a, b = (w["x"] + 100, w["y"] + 100), (w["x"] + 300, w["y"] + 200)
    assert wid == env.wid
    assert steps[0] == ("down", *a, 1) and steps[-1] == ("up", *b, 1) and steps[-2] == ("drag", *b, 1)
    assert [kind for kind, *_ in steps[1:-1]] == ["drag"] * 10
    xs = [x for _, x, _, _ in steps]
    assert xs == sorted(xs) and len(set(xs[1:-1])) == 10                # one straight pass, no jump back


def test_window_server_records_address_one_window():
    ws = vd._WindowServer.__new__(vd._WindowServer)
    sent = []
    ws._send = lambda wid, records, gap_s=0.0: sent.append((wid, records)) or True
    assert ws.make_key(0x78563412) and ws.active(0x78563412, True) and ws.active(0x78563412, False)
    (_, (press, release)), (_, (on,)), (_, (off,)) = sent
    for record in (press, release, on, off):
        assert len(record) == 0xF8 and record[0x04] == 0xF8
        assert record[0x3C:0x40] == bytes([0x12, 0x34, 0x56, 0x78])
    assert (press[0x08], release[0x08]) == (0x01, 0x02)
    assert press[0x3A] == 0x10 and press[0x20:0x30] == b"\xff" * 16
    assert (on[0x08], on[0x8A], off[0x08], off[0x8A]) == (0x0D, 0x01, 0x0D, 0x02)
    assert not any(on[0x20:0x30])
    assert all(wid == 0x78563412 for wid, _ in sent)


class Events:
    """Quartz's mouse event calls, recorded."""
    kCGEventSourceStateHIDSystemState, kCGMouseButtonLeft = 1, 0
    kCGEventLeftMouseDown, kCGEventLeftMouseUp, kCGEventMouseMoved, kCGEventLeftMouseDragged = 1, 2, 5, 6

    def __init__(self):
        self.posted = []

    def CGEventSourceCreate(self, state):
        return "source"

    def CGEventCreateMouseEvent(self, source, kind, point, button):
        return {"kind": kind, "at": point, "fields": {}, "flags": None}

    def CGEventSetFlags(self, ev, flags):
        ev["flags"] = flags

    def CGEventSetIntegerValueField(self, ev, field, value):
        ev["fields"][field] = value

    def CGEventPostToPid(self, pid, ev):
        self.posted.append((pid, ev))


@pytest.fixture
def pointer(monkeypatch):
    """_VirtualMacApp.mouse over recorded events and an app that believes it is active when `takes` says so."""
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(vd, "time", SimpleNamespace(monotonic=lambda: clock.now, monotonic_ns=lambda: 7,
                                                    sleep=lambda s: setattr(clock, "now", clock.now + s)))
    m = vd._VirtualMacApp.__new__(vd._VirtualMacApp)
    m.Q, m.pid, m.app = Events(), 42, "app"
    told, state = [], SimpleNamespace(active=False, takes=True)

    def active(wid, on):
        told.append(("active", wid, on))
        state.active = on and state.takes
        return True

    m.server = SimpleNamespace(active=active, make_key=lambda wid: told.append(("key", wid)) or True)
    m.attr = lambda el, name: state.active if name == "AXFrontmost" else None
    return m, told, state


def test_mouse_events_name_the_window_and_the_app_is_only_active_for_the_gesture(pointer):
    m, told, _ = pointer
    assert m.mouse(77, [("down", 300.0, 200.0, 1), ("up", 300.0, 200.0, 1)]) is True
    # told it is active before the first event and that it is not after the last, then its window made key again
    assert told == [("active", 77, True), ("active", 77, False), ("key", 77)]
    q = m.Q
    assert [(ev["kind"], ev["at"]) for _, ev in q.posted] == [
        (q.kCGEventMouseMoved, (300.0, 200.0)),
        (q.kCGEventLeftMouseDown, (-1.0, -1.0)), (q.kCGEventLeftMouseUp, (-1.0, -1.0)),   # the press off the page
        (q.kCGEventLeftMouseDown, (300.0, 200.0)), (q.kCGEventLeftMouseUp, (300.0, 200.0))]
    for pid, ev in q.posted:
        assert pid == 42 and ev["flags"] == 0
        assert (ev["fields"][40], ev["fields"][51], ev["fields"][91], ev["fields"][92]) == (42, 77, 77, 77)
    assert len({ev["fields"][58] for _, ev in q.posted}) == 1            # one gesture


def test_no_mouse_event_is_sent_to_an_app_that_did_not_become_active(pointer):
    m, told, state = pointer
    state.takes = False
    assert m.mouse(77, [("down", 300.0, 200.0, 1), ("up", 300.0, 200.0, 1)]) is False
    assert m.Q.posted == []
    assert told == [("active", 77, True), ("active", 77, True), ("active", 77, False), ("key", 77)]


@pytest.fixture
def focus_watch(monkeypatch):
    clock = SimpleNamespace(now=0.0)
    def sleep(seconds):
        clock.now += seconds
    monkeypatch.setattr(vd, "time", SimpleNamespace(monotonic=lambda: clock.now, sleep=sleep))

    def run(read_focus, watch_s=1.0):
        env = vd.VirtualDisplayEnv.__new__(vd.VirtualDisplayEnv)
        attempts = []
        def attr(_, name):
            _, frontmost, window = read_focus(clock.now)
            return frontmost if name == "AXFrontmost" else window
        env.m = SimpleNamespace(pid=100, app="app", target="agent", attr=attr,
                                front_app=lambda: read_focus(clock.now)[0],
                                activate=lambda pid: attempts.append((clock.now, pid)))
        env._return_front(99, watch_s)
        return attempts, clock.now
    return run


def test_safari_handback_waits_for_terminal_and_catches_reactivation(focus_watch):
    def focus(t):
        if t < 0.10 or 0.45 <= t < 0.65 or t >= 0.95:
            return 99, False, None  # Terminal
        return 100, True, "agent"   # Safari, twice within the watch period
    attempts, finished = focus_watch(focus)
    assert any(0.10 <= t < 0.45 for t, _ in attempts)
    assert any(0.65 <= t < 0.95 for t, _ in attempts)
    assert all(pid == 99 for _, pid in attempts)
    assert 1.25 <= finished < 1.45


def test_restore_respects_user_switch(focus_watch):
    # The person moved to a different app of their own: leave that app in front.
    attempts, finished = focus_watch(lambda t: (100, True, "agent") if t < 0.1 else (101, False, None))
    assert attempts == [(0.0, 99)]
    assert finished < 0.2


def test_app_front_with_another_window_is_still_handed_back(focus_watch):
    # Our app is frontmost showing a window that is not this agent's -- another agent's window of the shared
    # app, or the person's own window of it. We raised the app, so the front is handed back, not left to it.
    # (The old build returned here on any non-target window, which left a second agent's Safari in front.)
    def focus(t):
        return (100, True, "other") if t < 0.30 else (99, False, None)
    attempts, finished = focus_watch(focus, watch_s=0.0)
    assert attempts and all(pid == 99 for _, pid in attempts)
    assert len(attempts) >= 2           # it kept handing back while the app stayed in front
    assert 0.30 <= finished < 0.70


@pytest.mark.parametrize("unknown", [False, True])
def test_restoration_failure_is_bounded(focus_watch, unknown):
    def focus(t):
        assert t < 2.2, "The retry deadline moved"
        return (None, None, None) if unknown else (100, True, "agent")
    with pytest.raises(DesktopError, match="did not settle"):
        focus_watch(focus, watch_s=0.0)


def test_handback_follows_lsappinfo_not_axfrontmost(focus_watch):
    # lsappinfo (front_app) is the authority. While it says our app (100) is in front we hand the front back,
    # even when AXFrontmost, the app's own belief, disagrees: keyed on that alone the handback would never fire
    # and the action would time out.
    def focus(t):
        if t < 0.10:
            return 100, False, "agent"  # lsappinfo: our app is front; AXFrontmost says otherwise
        return 99, False, None          # the person's app is front again
    attempts, finished = focus_watch(focus, watch_s=0.0)
    assert attempts and attempts[0][0] == 0.0 and all(pid == 99 for _, pid in attempts)
    assert finished >= 0.40


def test_mcp_opens_requested_displays_and_releases_on_disconnect(mac):
    import asyncio
    from legato.mcp_server import build_server

    state, displays = mac
    server = build_server(virtual_display=vd.VirtualDisplayEnv)

    async def open_both():
        first = await server.call_tool("desktop_open", {"app": "Safari", "width": 900, "height": 600})
        second = await server.call_tool("desktop_open", {"app": "Safari"})
        one, two = [reply.content[0].text.split()[1] for reply in (first, second)]
        assert one != two
        assert [display.rect[2:] for display in displays] == [(900, 600), (1280, 800)]
        await server.call_tool("desktop_close", {"desktop_id": one})
        assert displays[0].handle is not None and displays[1].handle is not None     # kept for the next desktop
        assert "desktop_release_displays" in {t.name for t in await server.list_tools()}
        said = await server.call_tool("desktop_release_displays", {})
        assert said.content[0].text == ("disconnected 1 virtual display; 1 still in use by open desktops (close "
                                        "them, then call this again)")
        assert displays[0].handle is None and displays[1].handle is not None
        again = await server.call_tool("desktop_open", {"app": "Safari"})
        assert len(displays) == 3                                                    # two open at once: a second one
        await server.call_tool("desktop_close", {"desktop_id": again.content[0].text.split()[1]})
        assert displays[2].handle is not None

    asyncio.run(open_both())
    server.close_left()                                                              # the client went: none is left
    assert all(d.handle is None for d in displays) and state.person not in state.closed
    assert vd.display_counts() == {"created": 3, "removed": 3, "connected": 0, "in_use": 0}


def test_input_locks_coordinate_separate_agent_processes(tmp_path, monkeypatch):
    import subprocess
    import sys

    monkeypatch.setattr(vd, "_windows_dir", lambda: tmp_path / "windows")
    # A second process can take a different app's lock immediately. For the same app it
    # must wait until the first process releases that app.
    code = """
from pathlib import Path
import sys
import legato.virtual_display as vd
vd._windows_dir = lambda: Path(sys.argv[1]) / "windows"
with vd._app_input(2):
    print("ready", flush=True)
with vd._app_input(1):
    print("acquired", flush=True)
"""
    worker = None
    try:
        with vd._app_input(1):
            worker = subprocess.Popen([sys.executable, "-c", code, str(tmp_path)], stdout=subprocess.PIPE, text=True)
            assert worker.stdout.readline().strip() == "ready"
            with pytest.raises(subprocess.TimeoutExpired):
                worker.wait(timeout=0.1)
        assert worker.communicate(timeout=10)[0].strip() == "acquired"
        assert worker.returncode == 0
    finally:
        if worker is not None:
            worker.kill()
            worker.wait()

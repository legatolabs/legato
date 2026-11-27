"""Virtual display ownership, input routing and teardown without WindowServer."""
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
import time
import os

import pytest

from legato import Action, DesktopError, DesktopStartError, safety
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


@pytest.fixture
def mac(monkeypatch, tmp_path):
    import legato.background as bg
    folder = tmp_path / "windows"
    monkeypatch.setattr(bg, "_windows_dir", lambda: folder)
    monkeypatch.setattr(vd, "_windows_dir", lambda: folder)
    monkeypatch.setattr(vd, "sys", SimpleNamespace(platform="darwin"))
    displays = []
    state = Browser()

    def create(width, height):
        display = Display(2000 * (1 + len(displays)), width, height)
        displays.append(display)
        return display

    class App:
        # One AX application handle per agent. Kernel window/focus state is shared.
        def __getattr__(self, name):
            return getattr(state, name)

        def active(self):
            return state.front == state.pid

        def front_app(self):
            return state.front

        def attr(self, el, name):
            if el == state.app and name == "AXFrontmost":
                return self.active()
            return state.attr(el, name)

        def position(self, el, bounds):
            w = state.wins[state.app.extra["AXWindows"].index(el)]
            w["x"], w["y"] = bounds[0] + 16, bounds[1] + 40
            el.frame = w["x"], w["y"], w["w"], w["h"]

        def set(self, el, name, value):
            if name == "AXMain" and not getattr(state, "no_main", False):
                state.app.extra["AXFocusedWindow"] = el
            return state.set(el, name, value)

    monkeypatch.setattr(vd, "_VirtualMacApp", lambda *args, **kw: App())
    monkeypatch.setattr(vd, "_Display", create)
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
    assert all(d.handle is None for d in displays)
    assert state.person not in state.closed


def test_no_new_window_releases_display(mac):
    state, displays = mac
    state.new_window.title = "New Note"
    with pytest.raises(DesktopStartError, match="new agent window"):
        vd.VirtualDisplayEnv("Notes")
    assert displays[0].handle is None
    assert state.closed == []


def test_user_in_app_prevents_allocation(mac):
    state, displays = mac
    state.front = state.pid
    with pytest.raises(DesktopStartError, match="Switch to a different app"):
        vd.VirtualDisplayEnv("Safari")
    assert displays == []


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
        assert displays[0].handle is None and displays[1].handle is not None

    asyncio.run(open_both())
    server.close_left()
    assert displays[1].handle is None and state.person not in state.closed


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

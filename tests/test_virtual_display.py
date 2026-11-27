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
            if name == "AXMain":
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
    # even when AXFrontmost disagrees: live, AXFrontmost often reads None/False while the app is really frontmost,
    # so a handback keyed on it alone would never fire and the action would time out.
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

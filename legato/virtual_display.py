"""An app window on an extended display in the current macOS login session."""
from __future__ import annotations

import contextlib
import dataclasses
import io
import os
import sys
import threading
import time
from collections.abc import Iterator
from typing import Any

from legato import safety
from legato.actions import Action
from legato.background import BackgroundEnv, MacApp, _pump, _windows_dir, other_browser
from legato.display_helper import LeaseLost, _Pool, _Shared
from legato.env import DesktopError, DesktopStartError, Env, Obs


@contextlib.contextmanager
def _app_input(pid: int) -> Iterator[None]:
    """Agents share an app's main window and keyboard focus, even across MCP servers."""
    import fcntl
    # Keep these in a separate directory from the pid claims swept by background.py.
    folder = _windows_dir().parent / "input-locks"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (folder / str(pid)).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


# Where this process's displays come from: the helper every Legato process on the Mac shares, which keeps them
# connected after this process ends. With LEGATO_DISPLAY_HELPER=0, displays of this process's own, which go with it.
_POOL: Any = _Pool() if os.environ.get("LEGATO_DISPLAY_HELPER") == "0" else _Shared()


def release_displays() -> tuple[int, int]:
    """Disconnect the virtual displays kept for the next task, whichever Legato process used them last. A display
    under a desktop that is still open, in this process or another, stays until that desktop closes. Returns
    (displays disconnected, displays still in use). Calling it again, or with none kept, does nothing."""
    return _POOL.release_all()


def display_counts() -> dict[str, int]:
    """How many virtual displays have been made and disconnected since the display helper started, and how many are
    connected and in use now, across every Legato process: {"created", "removed", "connected", "in_use"}."""
    return _POOL.counts()


class _WindowServer:
    """The private WindowServer records a seat needs to work a window that is not in front. Each goes to the
    window's own app and nothing else: the person's app stays in front and keeps its key window, the window is not
    raised, and the pointer does not move (checked with the front app sampled every 20 ms, macOS 26.3). The record
    layouts are the ones window managers use for focus without raise. `ok` is False where macOS lacks the calls."""

    def __init__(self) -> None:
        import ctypes
        self.c = ctypes
        try:
            sky = ctypes.CDLL("/System/Library/PrivateFrameworks/SkyLight.framework/SkyLight")
            self.post = sky.SLPSPostEventRecordTo
            self.post.restype, self.post.argtypes = ctypes.c_int32, [ctypes.c_void_p, ctypes.c_char_p]
            self.connection = sky.CGSMainConnectionID
            self.connection.restype = ctypes.c_uint32
            self.owner = sky.SLSGetWindowOwner
            self.owner.restype = ctypes.c_int32
            self.owner.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32)]
            self.owner_psn = sky.SLSGetConnectionPSN
            self.owner_psn.restype, self.owner_psn.argtypes = ctypes.c_int32, [ctypes.c_uint32, ctypes.c_void_p]
            self.ok = True
        except (OSError, AttributeError):
            self.ok = False

    def _send(self, wid: int, records: list[bytes], gap_s: float = 0.0) -> bool:
        if not self.ok:
            return False
        owner, psn = self.c.c_uint32(), self.c.create_string_buffer(8)
        if self.owner(self.connection(), wid, self.c.byref(owner)) or self.owner_psn(owner.value, psn):
            return False
        sent = True
        for record in records:
            sent = self.post(psn, record) == 0 and sent
            time.sleep(gap_s)
        return sent

    @staticmethod
    def _record(wid: int, kind: int) -> bytearray:
        b = bytearray(0xF8)
        b[0x04], b[0x08] = 0xF8, kind
        b[0x3C:0x40] = wid.to_bytes(4, "little")
        return b

    def make_key(self, wid: int) -> bool:
        """Make window `wid` its app's key and main window. The app stays inactive and in the back."""
        records = []
        for kind in (0x01, 0x02):
            b = self._record(wid, kind)
            b[0x3A] = 0x10
            b[0x20:0x30] = b"\xff" * 16
            records.append(bytes(b))
        return self._send(wid, records)

    def active(self, wid: int, on: bool) -> bool:
        """Tell the app of window `wid` that it is (or no longer is) the active app with `wid` as its key window.
        Pages only take mouse events while their app believes that. WindowServer's own front app does not change."""
        b = self._record(wid, 0x0D)
        b[0x8A] = 0x01 if on else 0x02
        return self._send(wid, [bytes(b)])


class _VirtualMacApp(MacApp):
    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.server = _WindowServer()

    def active(self) -> bool:
        # NSWorkspace's frontmost app is stale in a process without a run loop. The app's own answer is current;
        # unknown counts as in front, so input pauses.
        return self.attr(self.app, "AXFrontmost") is not False

    def front_app(self) -> int | None:
        """The pid of the app that really is in front (not the owner of the topmost window on any display)."""
        import subprocess
        try:
            asn = subprocess.run(["lsappinfo", "front"], capture_output=True, text=True, timeout=5).stdout.strip()
            out = subprocess.run(["lsappinfo", "info", "-only", "pid", asn], capture_output=True, text=True,
                                 timeout=5).stdout
            return int(out.split("=")[-1])
        except (OSError, ValueError, subprocess.SubprocessError):
            return None

    def key(self, code: int, flags: int = 0, char: str | None = None) -> None:
        # A user can switch apps, or a dialog can take focus, during a long string.
        if self.active() or self.attr(self.app, "AXFocusedWindow") != self.target:
            raise safety.Unavailable("Keyboard focus changed. Input paused.")
        super().key(code, flags, char)

    def mouse(self, wid: int, steps: list[tuple[str, float, float, int]], gap_s: float = 0.03,
              settle_s: float = 0.1) -> bool:
        """Left-button mouse events for window `wid`, with its app in the back: each step is ("down", "drag" or
        "up", screen x, screen y, click count). False when they could not be sent. A web page only takes them while
        its app believes it is active, so the app is told so for the length of the gesture (`_WindowServer.active`)
        and told otherwise after it; WindowServer's own front app, the person's key window and the pointer are not
        touched. The events name the window and are posted to the app, led by a move and a press far off the page:
        without the window fields, or without that first press, the page saw nothing (Safari, macOS 26.3)."""
        q = self.Q
        if not self.server.active(wid, True):
            return False
        try:
            # The app acts on the record a moment later, and now and then not at all: asked twice, then given up,
            # so that a press the page would ignore is reported and not sent.
            for attempt in range(2):
                end = time.monotonic() + 0.4
                while self.attr(self.app, "AXFrontmost") is not True and time.monotonic() < end:
                    time.sleep(0.005)
                if self.attr(self.app, "AXFrontmost") is True:
                    break
                if attempt or not self.server.active(wid, True):
                    return False
            source = q.CGEventSourceCreate(q.kCGEventSourceStateHIDSystemState)
            group = time.monotonic_ns() & 0x3FFFFFFF
            kinds = {"move": q.kCGEventMouseMoved, "down": q.kCGEventLeftMouseDown,
                     "drag": q.kCGEventLeftMouseDragged, "up": q.kCGEventLeftMouseUp}

            def post(kind: str, x: float, y: float, phase: int, count: int) -> None:
                ev = q.CGEventCreateMouseEvent(source, kinds[kind], (x, y), q.kCGMouseButtonLeft)
                q.CGEventSetFlags(ev, 0)                   # not the modifiers the person is holding
                for field, value in ((0, phase), (1, count), (3, 0), (7, 3), (40, self.pid), (51, wid),
                                     (58, group), (91, wid), (92, wid)):
                    q.CGEventSetIntegerValueField(ev, field, value)
                q.CGEventPostToPid(self.pid, ev)
                time.sleep(gap_s)

            post("move", steps[0][1], steps[0][2], 2, 0)
            post("down", -1.0, -1.0, 1, 1)
            post("up", -1.0, -1.0, 2, 1)
            for kind, x, y, count in steps:
                post(kind, x, y, 3, count)
            time.sleep(settle_s)
            return True
        finally:
            self.server.active(wid, False)
            end = time.monotonic() + 1.0
            while self.attr(self.app, "AXFrontmost") is True and time.monotonic() < end:
                time.sleep(0.005)
            # Told it is not active, the app is left with no main window once this one closes, and then makes
            # none main when asked (see VirtualDisplayEnv._focus_own). Making the window key again prevents that.
            self.server.make_key(wid)

    def position(self, window: Any, frame: tuple[float, float, float, float]) -> None:
        """Move `window` to `frame` (x, y, width, height in screen points). A window that keeps its own size is
        only moved."""
        x, y, width, height = frame
        a = self.AS
        size = a.AXValueCreate(a.kAXValueCGSizeType, (width, height))
        position = a.AXValueCreate(a.kAXValueCGPointType, (x, y))
        self.set(window, "AXSize", size)  # Fixed-size windows can still fit.
        if not self.set(window, "AXPosition", position):
            raise DesktopStartError("The app refused to move its window on the virtual display")


def _usable(width: float, height: float) -> tuple[float, float, float, float]:
    """The part of a display its windows go in, from the display's top left: clear of the menu bar and the edges."""
    return (16.0, 40.0, width - 32.0, height - 64.0)


class VirtualDisplayEnv(BackgroundEnv):
    """One new app window on an extended macOS display, using the app's existing login. The display is leased from
    the display helper (legato.display_helper): one kept from an earlier desktop, of this process or another, when
    one is free, else a new one. `close` closes the window and leaves the display connected for the next desktop
    (`release_displays` disconnects them). For several windows on one display, see `Seat`.

    `on` is a `Seat`'s: (the display it leased, the part of it this window takes). The lease stays the seat's."""
    shell = None

    def __init__(self, app: str, width: int = 1280, height: int = 800, *,
                 confirm: safety.Confirm | str | None = "auto", fixed_wait_s: float | None = None,
                 launch_s: float = 30.0, on: tuple[Any, tuple[float, float, float, float]] | None = None):
        if sys.platform != "darwin":
            raise DesktopStartError("Virtual displays require a logged-in macOS session")
        if width < 320 or height < 240:
            raise DesktopStartError("The virtual display must be at least 320 by 240 pixels")
        if other_browser(app):
            raise DesktopStartError("Safari is the supported browser for window-targeted input")
        mac = _VirtualMacApp(app, launch_s=launch_s)
        with _app_input(mac.pid):
            # An app that has only just started does not answer Accessibility yet, and no answer counts as in front:
            # a desktop that had to start Safari was refused with "Switch to a different app".
            end = time.monotonic() + min(5.0, launch_s)
            while mac.attr(mac.app, "AXFrontmost") is None and time.monotonic() < end:
                _pump(0.1)
            if mac.active():
                raise DesktopStartError(f"Switch to a different app before giving {app} to an agent")
            self._closed = False
            if on is None:
                self.display, self._hold = _POOL.claim(width, height)
                self.area = _usable(width, height)
            else:                                 # a seat's display: the lease is the seat's to give up
                (self.display, self.area), self._hold = on, None
            try:
                super().__init__(app, mac=mac, confirm=confirm, fixed_wait_s=fixed_wait_s)
                if self.kind == "attached" or len(self.own) != 1:
                    raise DesktopStartError(f"{app} did not create a new agent window")
                self.wid = self.own[0]
                mac.target = self._ax[self.wid]
                self._place(self.area, DesktopStartError)
            except BaseException:
                claim, self._hold = self._hold, None
                self._closed = True
                try:
                    if hasattr(self, "opened"):
                        super().close()
                finally:
                    if claim is not None:
                        with contextlib.suppress(LeaseLost):
                            _POOL.release(self.display, claim)
                raise

    def _place(self, area: tuple[float, float, float, float], error: type[DesktopError] = DesktopError) -> None:
        bounds = self.display.bounds()
        if bounds is None:
            raise error("The virtual display disconnected")
        self.area = area
        self.m.position(self.m.target, (bounds[0] + area[0], bounds[1] + area[1], area[2], area[3]))
        end = time.monotonic() + 2
        while True:
            try:
                self.window()
                return
            except DesktopError:
                if time.monotonic() >= end:
                    raise error("The new window did not fit on its virtual display") from None
                _pump(0.05)

    def place(self, area: tuple[float, float, float, float]) -> None:
        """Move and size its window to `area` of its display: (x, y, width, height) in points from the display's
        top left. Returns once the window is there."""
        with _app_input(self.m.pid):
            self._place(area)

    def window(self) -> dict:
        # macOS keeps extended displays edge-adjacent, so opening or closing another agent's display renumbers the
        # origins and this display (with its window) slides to a new spot. The window follows within a few frames;
        # retry briefly so a sibling opening mid-action is not read as the window having left its display.
        end = time.monotonic() + 0.75
        while True:
            bounds = self.display.bounds()
            if bounds is not None:
                x, y, width, height = bounds
                for w in self.m.windows():
                    if w["id"] != self.wid:
                        continue
                    if x <= w["x"] and y <= w["y"] and w["x"] + w["w"] <= x + width and w["y"] + w["h"] <= y + height:
                        self.win = w
                        self.size = int(w["w"]), int(w["h"])
                        return w
                    break
            if time.monotonic() >= end:
                raise DesktopError("The agent window is no longer on its virtual display")
            time.sleep(0.05)

    def _ax_window(self) -> Any:
        return self.m.target

    def describe(self) -> str:
        return f"a new {self.app} window on its own virtual display"

    def give_back_front(self, before: int | None) -> None:
        if not hasattr(self, "wid"):  # A newly opened window may have activated its app.
            super().give_back_front(before)

    def _focus_own(self) -> bool | None:
        took = super()._focus_own()
        if not hasattr(self, "wid") or self.m.attr(self.m.app, "AXFocusedWindow") == self.m.target:
            return took
        # An app left with no main window does not make one main when asked through Accessibility: the request is
        # accepted and nothing changes, for every new window. Seen on Safari after it was told it is no longer
        # active (`_WindowServer.active`) and its key window then closed. WindowServer's make-key records do it,
        # with the app still in the back.
        if self.m.server.make_key(self.wid):
            end = time.monotonic() + 0.5
            while self.m.attr(self.m.app, "AXFocusedWindow") != self.m.target and time.monotonic() < end:
                time.sleep(0.02)
        return super()._focus_own()

    def _ready(self) -> int:
        self.window()
        before = self.m.front_app()
        if before is None:
            raise safety.Unavailable("Cannot identify the foreground app. Input paused.")
        if before == self.m.pid or self.m.active():
            raise safety.Unavailable(f"{self.app} is in front. Input paused until you switch apps.")
        if self._focus_own() is not True or self.m.attr(self.m.app, "AXFocusedWindow") != self.m.target:
            raise safety.Unavailable("The agent window could not acquire keyboard focus")
        return before

    def _return_front(self, before: int, watch_s: float = 0.0) -> None:
        """Keep the person's app in front after an action. Opening a URL or confirming a field can make the app
        (Safari) raise itself, and it can reactivate once after the first handback. Whenever the app is frontmost
        we raised it -- whichever of its windows has the keyboard, the person's or another agent's -- so the front
        is handed back to `before` until it sticks. Only a move to a *different* app is the person taking over, and
        is left alone. `watch_s` holds the success check open so a late reactivation is caught before returning."""
        watch_until = time.monotonic() + watch_s
        deadline = watch_until + 2.0
        stable_since = None
        next_attempt = 0.0
        while time.monotonic() < deadline:
            current = self.m.front_app()                 # lsappinfo: the reliable front signal
            if current not in (None, before, self.m.pid):
                return  # The person moved to a different app of their own.
            now = time.monotonic()
            # Success only once lsappinfo says the person's app is front. AXFrontmost, the app's own belief, is a
            # cross-check: the two can differ, so a handback keyed on the app's answer alone could never fire.
            if current == before and self.m.attr(self.m.app, "AXFrontmost") is not True:
                if stable_since is None:
                    stable_since = now
                if now >= watch_until and now - stable_since >= 0.3:
                    return
            else:
                stable_since = None
                if next_attempt <= now:                  # our app is (or may be) in front: give it back
                    self.m.activate(before)
                    next_attempt = now + 0.15
            time.sleep(0.05)
        raise DesktopError("Foreground focus did not settle. The action may already have completed. "
                           "Check the agent window before retrying.")

    def act(self, action: Action) -> Obs:
        with _app_input(self.m.pid):
            before = self._ready()
            try:
                return super().act(action)
            finally:
                self._return_front(before)

    def _hit(self, x: float, y: float) -> Any:
        el = self.m.element_at(x, y)
        if el is None or self._owns(el) is not True:
            raise safety.Unavailable("The clicked control could not be identified in the agent window")
        return el

    def _mouse(self, t: str, x: float, y: float, to: tuple[float, float] | None = None) -> bool:
        """Where Accessibility has nothing to press, in a web page: a canvas, a map, an element that only listens
        for the mouse. The gesture stays inside the page, so it cannot move, zoom or close the window."""
        page = self._page_at(x, y)
        if page is None or (to is not None and self._page_at(*to) != page):
            return False
        if t == "drag":
            assert to is not None
            n = 10
            steps = [("down", x, y, 1)] + [("drag", x + (to[0] - x) * i / n, y + (to[1] - y) * i / n, 1)
                                          for i in range(1, n + 1)] + [("up", to[0], to[1], 1)]
        else:
            clicks = {"click": 1, "double_click": 2, "triple_click": 3}[t]
            steps = [(kind, x, y, i) for i in range(1, clicks + 1) for kind in ("down", "up")]
        return self.m.mouse(self.wid, steps)

    def open_url(self, url: str, wait_s: float = 15.0) -> None:
        with _app_input(self.m.pid):
            before = self._ready()
            try:
                if self.app.lower() not in ("safari", "com.apple.safari") or not self._load(self.m.target, url, wait_s):
                    raise DesktopError("Could not open the URL in the agent's Safari window")
            finally:
                self._return_front(before, 1.0)

    def close(self) -> None:
        with _app_input(self.m.pid):
            if self._closed:                      # closed already: the display may be another desktop's by now
                return
            self._closed = True
            claim, self._hold = self._hold, None
            try:
                super().close()
            finally:
                if claim is not None:             # its own lease; a seat's window leaves the seat's alone
                    with contextlib.suppress(LeaseLost):      # the helper went, and the display with it
                        _POOL.release(self.display, claim)


class Seat(Env):
    """A desktop of its own for one agent: one virtual display with several app windows on it, in this Mac's login.

    `open(app, url=None)` puts a new window of an app on the display, beside the ones already there; the windows
    share the display's width in columns, in the order they were opened. `observe()` is one screenshot of the whole
    display. `act()` takes coordinates in pixels of that screenshot: a click, drag or scroll goes to the window under
    its point, and typed text and keys go to the active window, the one clicked or opened last (outlined in the
    screenshot). Each window is worked as a `VirtualDisplayEnv` works its one window, so the same limits hold: the
    person's app stays in front, and input to a window pauses while its app is in front. A window that will not
    shrink to its column overlaps its neighbour; the active one is then on top, and gets the clicks there.

    The display is leased from the display helper when the seat is made. `close()` closes the seat's windows and
    leaves the display connected for the next desktop (`release_displays` disconnects it)."""
    shell = None
    GAP = 8                                   # points between two windows
    NARROWEST = 300                           # points: no column is made narrower than this
    BACKGROUND, OUTLINE = (38, 38, 42), (10, 132, 255)

    def __init__(self, width: int = 1280, height: int = 800, *, confirm: safety.Confirm | str | None = "auto",
                 fixed_wait_s: float | None = None, launch_s: float = 30.0):
        if sys.platform != "darwin":
            raise DesktopStartError("Virtual displays require a logged-in macOS session")
        if width < 320 or height < 240:
            raise DesktopStartError("The virtual display must be at least 320 by 240 pixels")
        self.confirm = safety.default_confirm() if confirm == "auto" else confirm
        self.launch_s = launch_s
        self.wh = (int(width), int(height))
        self.windows: dict[int, VirtualDisplayEnv] = {}      # by the number `open` gave each, which it keeps
        self.order: list[int] = []            # back to front; the last is the active window
        self._count = 0
        self._lock = threading.RLock()
        self._hold: Any = None                # the lease on its display; None once the seat is closed
        Env.__init__(self, self._png, None, fixed_wait_s=fixed_wait_s)
        self.display, self._hold = _POOL.claim(*self.wh)

    @property
    def active(self) -> int | None:
        """The number of the window that typed text and keys go to, or None when the seat has no window."""
        return self.order[-1] if self.order else None

    # ------------------------------------------------------------ its windows
    def open(self, app: str, url: str | None = None) -> int:
        """Open a new window of `app` on this seat's display, with `url` loaded in it when given (Safari), and make
        it the active window. The windows already there are made narrower first. Returns the window's number.
        Raises DesktopStartError, and leaves the seat as it was, when the app gives no new window or there is no
        room for one more."""
        with self._lock:
            self._open()
            columns = self._columns(len(self.windows) + 1)
            env = None
            try:
                for n, area in zip(self.windows, columns):
                    self.windows[n].place(area)
                env = VirtualDisplayEnv(app, *self.wh, confirm=self.confirm, fixed_wait_s=self.fixed_wait_s,
                                        launch_s=self.launch_s, on=(self.display, columns[-1]))
                if url:
                    env.open_url(url)
            except BaseException:
                try:
                    if env is not None:
                        env.close()
                finally:
                    self._tile()
                raise
            self._count += 1
            self.windows[self._count] = env
            self.order.append(self._count)
            return self._count

    def close_window(self, number: int) -> None:
        """Close window `number` (a browser window closes; a document stays open in its app, off this seat) and
        give its room to the others."""
        with self._lock:
            self._open()
            env = self._window(number)
            del self.windows[number]
            self.order.remove(number)
            try:
                env.close()
            finally:
                self._tile()

    def layout(self) -> list[dict]:
        """Where each window is in the screenshot: {"window", "app", "x", "y", "width", "height", "active"}, in
        the order they were opened."""
        with self._lock:
            self._open()
            bx, by = self._origin()
            out = []
            for n, env in self.windows.items():
                w = env.window()
                out.append({"window": n, "app": env.app, "x": round(w["x"] - bx), "y": round(w["y"] - by),
                            "width": int(w["w"]), "height": int(w["h"]), "active": n == self.active})
            return out

    def describe(self) -> str:
        width, height = self.wh
        said = [f"window {v['window']}: {v['app']} at ({v['x']}, {v['y']}), {v['width']}x{v['height']}"
                + (", active" if v["active"] else "") for v in self.layout()]
        return (f"a {width}x{height} virtual display of its own with "
                + ("no window yet" if not said else "; ".join(said)))

    def read(self, max_chars: int = 8000) -> str:
        """The text of every window, the active one first, each under a line naming it (as `BackgroundEnv.read`
        gives one window's). At most `max_chars` characters, shared between the windows."""
        with self._lock:
            self._open()
            if not self.windows:
                return "this desktop has no window yet"
            each = max(1, (max(1, int(max_chars)) - (len(self.windows) - 1)) // len(self.windows))   # less the joins
            parts = []
            for n in reversed(self.order):
                head = f"window {n}: {self.windows[n].app}" + (" [active]" if n == self.active else "")
                parts.append((head + "\n" + self.windows[n].read(max(1, each - len(head) - 1)))[:each])
            return "\n".join(parts)[:max(1, int(max_chars))]

    def close(self) -> None:
        """Close the seat's windows and give up its display, which stays connected for the next desktop. Calling
        it again does nothing."""
        with self._lock:
            hold, self._hold = self._hold, None
            if hold is None:
                return
            try:
                for n in list(reversed(self.order)):
                    try:
                        self.windows.pop(n).close()
                    except Exception:  # noqa: BLE001 - the other windows still close, and the display is given up
                        pass
                self.order.clear()
            finally:
                with contextlib.suppress(LeaseLost):          # the helper went, and the display with it
                    _POOL.release(self.display, hold)

    # ------------------------------------------------------------ seeing and acting
    def act(self, action: Action) -> Obs:
        """Run `action` in the window it is for and return the whole display. Raises `safety.Unavailable` when no
        window can take it: a click outside every window, a drag from one window into another, keys with no window
        open."""
        with self._lock:
            self._open()
            if action.done:
                return self.observe()
            if action.type == "wait" and not self.windows:
                time.sleep(1.0)
                return self.observe()
            pointed = action.x is not None and action.y is not None
            if action.type in ("click", "double_click", "triple_click", "right_click", "drag") or (
                    action.type == "scroll" and pointed):
                if not pointed:
                    raise safety.Unavailable(f"{action.type} needs x and y")
                number, dx, dy = self._at(action.x, action.y)
                moved: dict[str, Any] = {"x": round(action.x - dx), "y": round(action.y - dy)}
                if action.type == "drag":
                    if action.x2 is None or action.y2 is None:
                        raise safety.Unavailable("drag needs an end point")
                    if self._at(action.x2, action.y2)[0] != number:
                        raise safety.Unavailable(f"{action.describe()}: a drag has to start and end in one window")
                    moved.update(x2=round(action.x2 - dx), y2=round(action.y2 - dy))
                if action.type != "scroll":       # a click in a window makes it the active one, as on any desktop
                    self.order.remove(number)
                    self.order.append(number)
                action = dataclasses.replace(action, **moved)
            elif self.active is None:
                raise safety.Unavailable(f"{action.describe()}: this desktop has no window yet; open one first")
            else:
                number = self.active
            env = self.windows[number]
            obs = env.act(action)
            t = time.monotonic()
            png = self._png({number: obs.screenshot})
            self.last = {**env.last, "obs_s": env.last.get("obs_s", 0.0) + time.monotonic() - t, "window": number}
            return Obs(png, *self.wh)

    def _at(self, x: float, y: float) -> tuple[int, float, float]:
        """(the number of the front window at seat point (x, y), and where its top left is in the seat)."""
        bx, by = self._origin()
        for n in reversed(self.order):
            w = self.windows[n].window()
            left, top = w["x"] - bx, w["y"] - by
            if left <= x < left + w["w"] and top <= y < top + w["h"]:
                return n, left, top
        raise safety.Unavailable(f"no window is at ({x}, {y}) of this desktop"
                                 + (": it has none yet; open one first" if not self.windows else
                                    ": click inside one of its windows"))

    def _png(self, taken: dict[int, bytes] | None = None) -> bytes:
        """The display as one picture: each window where it is, back to front, on a plain background, with the
        active one outlined. `taken` has the screenshots already in hand, by window number."""
        from PIL import Image, ImageDraw
        with self._lock:
            self._open()
            bx, by = self._origin()
            canvas = Image.new("RGB", self.wh, self.BACKGROUND)
            for n in self.order:
                env = self.windows[n]
                try:
                    if taken and n in taken and env.win is not None:
                        w, png = env.win, taken[n]
                    else:
                        w, png = env._capture()
                except LeaseLost:
                    raise
                except DesktopError as e:
                    raise DesktopError(f"window {n} ({env.app}): {e}. Close it (close_window({n})) to go on with "
                                       "the others") from None
                picture = Image.open(io.BytesIO(png)).convert("RGB")
                size = (int(w["w"]), int(w["h"]))
                if picture.size != size:
                    picture = picture.resize(size)
                left, top = round(w["x"] - bx), round(w["y"] - by)
                if n == self.active and len(self.order) > 1:
                    ImageDraw.Draw(canvas).rectangle((left - 3, top - 3, left + size[0] + 2, top + size[1] + 2),
                                                     fill=self.OUTLINE)
                canvas.paste(picture, (left, top))
            out = io.BytesIO()
            canvas.save(out, "PNG")
            return out.getvalue()

    def _origin(self) -> tuple[float, float]:
        bounds = self.display.bounds()
        if bounds is None:
            raise DesktopError("The virtual display disconnected")
        return bounds[0], bounds[1]

    def _open(self) -> None:
        if self._hold is None:
            raise DesktopError("this desktop is closed")

    def _window(self, number: int) -> VirtualDisplayEnv:
        if number not in self.windows:
            have = ", ".join(str(n) for n in self.windows) or "none"
            raise DesktopError(f"this desktop has no window {number} (its windows: {have})")
        return self.windows[number]

    def _columns(self, count: int) -> list[tuple[float, float, float, float]]:
        x, y, width, height = _usable(*self.wh)
        each = (width - self.GAP * (count - 1)) // count
        if each < self.NARROWEST:
            raise DesktopStartError(f"this {self.wh[0]}x{self.wh[1]} desktop has no room for {count} windows side by "
                                    "side: close one first, or open a wider desktop")
        return [(x + i * (each + self.GAP), y, float(each), height) for i in range(count)]

    def _tile(self) -> None:
        """Give each window its column. A window that cannot be moved keeps its place: the rest are still placed."""
        if not self.windows:
            return
        for n, area in zip(list(self.windows), self._columns(len(self.windows))):
            with contextlib.suppress(DesktopError):
                self.windows[n].place(area)

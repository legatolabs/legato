"""An app window on an extended display in the current macOS login session."""
from __future__ import annotations

import contextlib
import secrets
import sys
import threading
import time
from collections.abc import Iterator
from typing import Any

from legato import safety
from legato.actions import Action
from legato.background import BackgroundEnv, MacApp, _pump, _windows_dir, other_browser
from legato.env import DesktopError, DesktopStartError, Obs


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


class _Display:
    """Retaining the CGVirtualDisplay keeps the screen connected to WindowServer."""
    def __init__(self, width: int, height: int):
        import Quartz as Q
        import dispatch
        import objc
        self.q = Q
        try:
            descriptor = objc.lookUpClass("CGVirtualDisplayDescriptor").new()
            display_type = objc.lookUpClass("CGVirtualDisplay")
            mode_type = objc.lookUpClass("CGVirtualDisplayMode")
            settings = objc.lookUpClass("CGVirtualDisplaySettings").new()
        except objc.nosuchclass_error as e:
            raise DesktopStartError("This version of macOS lacks CGVirtualDisplay support") from e
        serial = secrets.randbelow(0x7ffffffe) + 1
        descriptor.setName_(f"Legato {serial:x}")
        descriptor.setVendorID_(0xF0F0)
        descriptor.setProductID_(1)
        descriptor.setSerialNum_(serial)
        if descriptor.respondsToSelector_("setSerialNumber:"):
            descriptor.setSerialNumber_(serial)
        descriptor.setMaxPixelsWide_(width)
        descriptor.setMaxPixelsHigh_(height)
        descriptor.setSizeInMillimeters_((width * 25.4 / 96, height * 25.4 / 96))
        descriptor.setRedPrimary_((0.64, 0.33))
        descriptor.setGreenPrimary_((0.30, 0.60))
        descriptor.setBluePrimary_((0.15, 0.06))
        descriptor.setWhitePoint_((0.3127, 0.3290))
        descriptor.setQueue_(dispatch.dispatch_get_global_queue(0, 0))
        self.handle = display_type.alloc().initWithDescriptor_(descriptor)
        mode = mode_type.alloc().initWithWidth_height_refreshRate_(width, height, 60.0)
        settings.setModes_([mode] if mode is not None else [])
        if self.handle is None or mode is None or not self.handle.applySettings_(settings):
            self.close()
            raise DesktopStartError("WindowServer could not create the virtual display")
        end = time.monotonic() + 5
        while self.bounds() is None:
            if time.monotonic() >= end:
                self.close()
                raise DesktopStartError("macOS did not activate the virtual display as an extended screen")
            _pump(0.05)

    def bounds(self) -> tuple[float, float, float, float] | None:
        if self.handle is None:
            return None
        q, did = self.q, self.handle.displayID()
        if not q.CGDisplayIsActive(did) or q.CGDisplayIsMain(did) or q.CGDisplayIsInMirrorSet(did):
            return None
        r = q.CGDisplayBounds(did)
        return (r.origin.x, r.origin.y, r.size.width, r.size.height)

    def close(self) -> None:
        self.handle = None


class _Pool:
    """This process's virtual displays, kept between tasks. Connecting or removing a display is a change to the
    whole Mac's screen layout: WindowServer tells every running app each time. So a display is made only when no
    kept one is free (one per seat open at the same moment), a seat that closes gives up its claim and leaves the
    display connected for the next seat, and the displays go when `release_all` is called or the process ends."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.seats: list[dict] = []           # {"display", "size", "owner"}; owner is None while it is free
        self.created = self.removed = 0
        self.retain = True
        self.at_exit = False

    def claim(self, width: int, height: int) -> tuple[Any, object]:
        """A connected display of that size and the claim on it: a free one that was kept, else a new one."""
        with self.lock:
            for seat in [s for s in self.seats if s["owner"] is None and s["display"].bounds() is None]:
                self._remove(seat)            # disconnected while it waited
            free = [s for s in self.seats if s["owner"] is None]
            seat = next((s for s in free if s["size"] == (width, height)), None)
            if seat is None:
                if free:                      # a free one of another size: replaced, so the count stays at one a seat
                    self._remove(free[0])
                seat = {"display": _Display(width, height), "size": (width, height), "owner": None}
                self.seats.append(seat)
                self.created += 1
                if not self.at_exit:
                    import atexit
                    atexit.register(self.shutdown)
                    self.at_exit = True
            seat["owner"] = object()
            return seat["display"], seat["owner"]

    def release(self, display: Any, owner: object) -> bool:
        """Give up `owner`'s claim; the display stays connected for the next seat. False, and nothing changes, when
        that claim is not the one on the display any more: it was released before, and the display may be another
        seat's by now."""
        with self.lock:
            seat = next((s for s in self.seats if s["display"] is display), None)
            if seat is None or owner is None or seat["owner"] is not owner:
                return False
            seat["owner"] = None
            if not self.retain or display.bounds() is None:
                self._remove(seat)
            return True

    def release_all(self) -> tuple[int, int]:
        """Disconnect every display no seat holds. Returns (disconnected, still held by open seats)."""
        with self.lock:
            free = [s for s in self.seats if s["owner"] is None]
            for seat in free:
                self._remove(seat)
            return len(free), len(self.seats)

    def shutdown(self) -> None:
        """The process is ending: disconnect the free displays now, and each held one as its seat closes."""
        self.retain = False
        self.release_all()

    def counts(self) -> dict[str, int]:
        with self.lock:
            held = sum(s["owner"] is not None for s in self.seats)
            return {"created": self.created, "removed": self.removed, "connected": len(self.seats), "in_use": held}

    def _remove(self, seat: dict) -> None:
        seat["display"].close()
        self.seats.remove(seat)
        self.removed += 1


_POOL = _Pool()


def release_displays() -> tuple[int, int]:
    """Disconnect the virtual displays this process keeps for its next task. A display under a desktop that is still
    open stays until that desktop closes. Returns (displays disconnected, displays still in use). Calling it again,
    or with none kept, does nothing."""
    return _POOL.release_all()


def display_counts() -> dict[str, int]:
    """How many virtual displays this process has made and disconnected so far, and how many are connected and in
    use now: {"created", "removed", "connected", "in_use"}."""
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

    def position(self, window: Any, bounds: tuple[float, float, float, float]) -> None:
        x, y, width, height = bounds
        a = self.AS
        size = a.AXValueCreate(a.kAXValueCGSizeType, (width - 32, height - 64))
        position = a.AXValueCreate(a.kAXValueCGPointType, (x + 16, y + 40))
        self.set(window, "AXSize", size)  # Fixed-size windows can still fit.
        if not self.set(window, "AXPosition", position):
            raise DesktopStartError("The app refused to move its new window to the virtual display")


class VirtualDisplayEnv(BackgroundEnv):
    """One new app window on an extended macOS display, using the app's existing login. The display is one this
    process kept from an earlier desktop when one is free, else a new one; `close` closes the window and leaves the
    display connected for the next desktop (`release_displays` disconnects them)."""
    shell = None

    def __init__(self, app: str, width: int = 1280, height: int = 800, *,
                 confirm: safety.Confirm | str | None = "auto", fixed_wait_s: float | None = None,
                 launch_s: float = 30.0):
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
            self.display, self._hold = _POOL.claim(width, height)
            try:
                super().__init__(app, mac=mac, confirm=confirm, fixed_wait_s=fixed_wait_s)
                if self.kind == "attached" or len(self.own) != 1:
                    raise DesktopStartError(f"{app} did not create a new agent window")
                self.wid = self.own[0]
                mac.target = self._ax[self.wid]
                bounds = self.display.bounds()
                if bounds is None:
                    raise DesktopStartError("The virtual display disconnected")
                mac.position(mac.target, bounds)
                end = time.monotonic() + 2
                while True:
                    try:
                        self.window()
                        break
                    except DesktopError:
                        if time.monotonic() >= end:
                            raise DesktopStartError("The new window did not fit on its virtual display") from None
                        _pump(0.05)
            except BaseException:
                claim, self._hold = self._hold, None
                try:
                    if hasattr(self, "opened"):
                        super().close()
                finally:
                    _POOL.release(self.display, claim)
                raise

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
            claim, self._hold = self._hold, None
            if claim is None:                     # closed already: the display may be another desktop's by now
                return
            try:
                super().close()
            finally:
                _POOL.release(self.display, claim)

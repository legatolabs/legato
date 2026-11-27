"""An app window on an extended display in the current macOS login session."""
from __future__ import annotations

import contextlib
import secrets
import sys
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


class _VirtualMacApp(MacApp):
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

    def position(self, window: Any, bounds: tuple[float, float, float, float]) -> None:
        x, y, width, height = bounds
        a = self.AS
        size = a.AXValueCreate(a.kAXValueCGSizeType, (width - 32, height - 64))
        position = a.AXValueCreate(a.kAXValueCGPointType, (x + 16, y + 40))
        self.set(window, "AXSize", size)  # Fixed-size windows can still fit.
        if not self.set(window, "AXPosition", position):
            raise DesktopStartError("The app refused to move its new window to the virtual display")


class VirtualDisplayEnv(BackgroundEnv):
    """One new app window on an extended macOS display, using the app's existing login."""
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
            if mac.active():
                raise DesktopStartError(f"Switch to a different app before giving {app} to an agent")
            self.display = _Display(width, height)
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
                try:
                    if hasattr(self, "opened"):
                        super().close()
                finally:
                    self.display.close()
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
            # Success only once lsappinfo says the person's app is front. AXFrontmost is a cross-check: it often
            # reads None while our app is in fact frontmost, so a handback keyed on it alone would never fire.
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
            if self.display.handle is None:
                return
            try:
                super().close()
            finally:
                self.display.close()

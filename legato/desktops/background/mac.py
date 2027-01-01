"""The macOS layer under background mode: an app's process, windows and Accessibility elements (`MacApp`), and a
window's pixels captured even when other windows cover it."""
from __future__ import annotations

import importlib
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from legato.desktops.background.common import own_browser
from legato.desktops.background.stall import _note_stall, _stall_left, _within
from legato.desktops.env import DesktopError, DesktopStartError


def _cg_png(img: Any) -> bytes:
    """A CGImage as PNG bytes."""
    from AppKit import NSBitmapImageRep, NSPNGFileType
    rep = NSBitmapImageRep.alloc().initWithCGImage_(img)
    return bytes(rep.representationUsingType_properties_(NSPNGFileType, None))


BLACK_MAX = 4        # brightest pixel, 0-255, of an image counted as all black (macOS 26 returns exact zeros)


def _black(png: bytes) -> bool:
    """Is the image all black (or unreadable as one, which is not black)?"""
    import io

    from PIL import Image
    try:
        return Image.open(io.BytesIO(png)).convert("L").getextrema()[1] <= BLACK_MAX
    except (OSError, ValueError):
        return False


def _screencapture(window_id: int, rect: tuple[float, float, float, float],
                   hosts: list[tuple[float, float, float, float]] = (), scale: float | None = None) -> bytes | None:
    """PNG of window `window_id` at `rect` (screen points) with macOS's `screencapture`, one pixel per point, or None.

    For a sheet, `screencapture` takes the whole window it hangs from (seen with Chess's New Game sheet): if the image
    is the size of one of `hosts` (the app's windows around `rect`) at the display's `scale`, rect's part is cut out
    of it, so the image still matches the coordinates the model gets."""
    import io
    import os
    import tempfile

    from PIL import Image
    fd, path = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    try:
        r = subprocess.run(["screencapture", "-x", "-o", "-t", "png", f"-l{window_id}", path], capture_output=True,
                           timeout=15)
        data = open(path, "rb").read()
        if r.returncode != 0 or not data:
            return None
        im = Image.open(io.BytesIO(data))
        x, y, w, h = rect
        size = (int(w), int(h))

        def fits(fw: float, fh: float) -> bool:
            return abs(im.width - fw * scale) <= 2 and abs(im.height - fh * scale) <= 2
        if scale and not fits(w, h):
            host = next(((hx, hy, hw, hh) for hx, hy, hw, hh in hosts if fits(hw, hh)), None)
            if host is not None:
                im = im.crop((round((x - host[0]) * scale), round((y - host[1]) * scale),
                              round((x - host[0] + w) * scale), round((y - host[1] + h) * scale)))
        if size[0] > 0 and size[1] > 0 and im.size != size:
            im = im.resize(size, Image.LANCZOS)
        buf = io.BytesIO()
        im.convert("RGB").save(buf, "PNG")
        return buf.getvalue()
    except (subprocess.TimeoutExpired, OSError, ValueError):
        return None
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def _pump(seconds: float) -> None:
    """Wait while letting AppKit catch up. NSWorkspace's list of running apps is only refreshed by the run loop, so in
    a plain `time.sleep` loop an app opened after the first look is never seen (it was: "Safari did not start" with
    Safari running)."""
    from Foundation import NSDate, NSRunLoop
    NSRunLoop.currentRunLoop().runUntilDate_(NSDate.dateWithTimeIntervalSinceNow_(seconds))


BUNDLE_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9-]*(?:\.[a-zA-Z0-9-]+)+")


# Prefs for Legato's own Firefox profile: no first-run pages, default-browser prompt or tips to cover its window.
FIREFOX_PREFS = {"browser.shell.checkDefaultBrowser": False, "browser.aboutwelcome.enabled": False,
                 "browser.startup.homepage_override.mstone": "ignore", "browser.startup.page": 0,
                 "startup.homepage_welcome_url": "", "datareporting.policy.dataSubmissionPolicyBypassNotification": True,
                 "browser.tabs.warnOnClose": False, "browser.warnOnQuit": False}


def browser_profile(browser: str) -> Path:
    """The profile Legato runs its own `browser` ("firefox" or "chrome") with, next to the saved config, kept between
    runs so a site signed in to there once stays signed in. Firefox's prefs are written each time."""
    import json

    from legato.config import path
    d = path().parent / "browsers" / browser
    d.mkdir(parents=True, exist_ok=True)
    if browser == "firefox":
        (d / "user.js").write_text("".join(f"user_pref({json.dumps(k)}, {json.dumps(v)});\n"
                                           for k, v in FIREFOX_PREFS.items()), encoding="utf-8")
    return d


def own_args(browser: str, profile: Path) -> list[str]:
    """The arguments that start `browser` as a process of its own with `profile`. The first one names the profile
    (it finds the process again). Chrome also opens its DevTools socket on a free port of 127.0.0.1."""
    if browser == "chrome":
        return [f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check",
                "--remote-debugging-port=0"]
    return ["-profile", str(profile), "--no-remote"]


def bundle_id_for_name(name: str) -> str | None:
    """Resolve an installed application name without launching it."""
    from AppKit import NSWorkspace
    from Foundation import NSBundle
    path = NSWorkspace.sharedWorkspace().fullPathForApplication_(name)
    bundle = NSBundle.bundleWithPath_(path) if path else None
    return bundle.bundleIdentifier() if bundle else None


# Every name this module reads from the macOS frameworks. pyobjc resolves a name on its first use by popping it from a
# table, so two threads using one for the first time together raise KeyError: one of two desktops opened at the same
# moment failed with KeyError('CGWindowListCopyWindowInfo'). _preload reads them all, one thread at a time. A test
# holds this list to what the module reads.
_FRAMEWORK_NAMES: dict[str, tuple[str, ...]] = {
    "Quartz": ("CGDisplayCopyDisplayMode", "CGDisplayModeGetPixelWidth", "CGDisplayModeGetWidth", "CGEventCreate",
               "CGEventCreateKeyboardEvent", "CGEventGetLocation", "CGEventKeyboardSetUnicodeString",
               "CGEventPostToPid", "CGEventSetFlags", "CGGetDisplaysWithPoint", "CGPointMake", "CGRectMake",
               "CGWindowListCopyWindowInfo", "CGWindowListCreateImageFromArray", "kCGNullWindowID",
               "kCGWindowImageBoundsIgnoreFraming", "kCGWindowImageNominalResolution",
               "kCGWindowListOptionOnScreenOnly"),
    "ApplicationServices": ("AXUIElementCopyActionNames", "AXUIElementCopyAttributeValue",
                            "AXUIElementCopyElementAtPosition", "AXUIElementCopyMultipleAttributeValues",
                            "AXUIElementCopyParameterizedAttributeValue", "AXUIElementCreateApplication",
                            "AXUIElementIsAttributeSettable", "AXUIElementPerformAction",
                            "AXUIElementSetAttributeValue", "AXValueCreate", "AXValueGetType", "AXValueGetValue",
                            "AXValueRef", "kAXValueAXErrorType", "kAXValueCFRangeType", "kAXValueCGPointType",
                            "kAXValueCGSizeType"),
    "CoreFoundation": ("CFRangeMake",),
}
_frameworks_lock = threading.Lock()
_frameworks_loaded = False


def _preload() -> None:
    """Read every name in _FRAMEWORK_NAMES once, so no later use of one is a first use."""
    global _frameworks_loaded
    with _frameworks_lock:
        if _frameworks_loaded:
            return
        for module, names in _FRAMEWORK_NAMES.items():
            framework = importlib.import_module(module)
            for name in names:
                getattr(framework, name, None)    # a name this pyobjc lacks fails where it is used, as before
        _frameworks_loaded = True


class MacApp:
    """The few macOS calls background mode needs, for one app. Tests swap in a fake with the same methods.

    Coordinates here are screen points, origin at the top left of the main display. Elements are AXUIElements."""

    profile: Path | None = None               # a browser of its own, run with this profile
    launched = False                          # started here (its first window is then this desktop's)
    devtools: Any = None                      # Chrome's DevTools socket (legato.desktops.background.cdp)

    def __init__(self, app: str, launch_s: float = 30.0, profile: Path | None = None):
        """launch_s: how long to wait for the app to start when it is not running (DesktopStartError after it).
        profile (Firefox, Chrome): run a copy of its own with this profile, a process apart from the person's, so the
        keys posted to it can't reach their windows. It is found by its profile, never by the app's name. Chrome's
        copy is then driven over its DevTools socket (`devtools`)."""
        try:
            import ApplicationServices as AS
            import Quartz
            from AppKit import NSWorkspace
            _preload()
        except ImportError as e:
            raise ImportError('background mode needs the Mac extras: pip install "legatolabs[local]"') from e
        self.AS, self.Q, self.ws = AS, Quartz, NSWorkspace.sharedWorkspace()
        self.name = app
        self.profile = profile
        self.flag = "-b" if re.fullmatch(r"[\w-]+(\.[\w-]+)+", app) else "-a"     # a bundle id, or a name
        self.pid = self._find() or self._launch(launch_s)
        if profile is not None and own_browser(app) == "chrome":
            from legato.desktops.background.cdp import DevTools
            self.devtools = DevTools(profile)
        self.app = AS.AXUIElementCreateApplication(self.pid)
        # Chromium and Electron build their Accessibility tree only when asked: without it a click finds nothing
        AS.AXUIElementSetAttributeValue(self.app, "AXManualAccessibility", True)

    # ------------------------------------------------------------ the app and its window
    def _find(self) -> int | None:
        if self.profile is not None:
            return self._find_own()
        if self.flag == "-a":
            for a in self.ws.runningApplications():
                if self.name in (a.localizedName(), a.bundleIdentifier()):
                    return int(a.processIdentifier())
        # NSWorkspace's list is refreshed only by the main run loop, so in a long-lived process (the MCP server runs
        # tools on worker threads) it can miss an app opened after the first look. Asking by bundle id is always fresh.
        if bid := self._bundle_id():
            from AppKit import NSRunningApplication
            for a in NSRunningApplication.runningApplicationsWithBundleIdentifier_(bid) or []:
                return int(a.processIdentifier())
        return None

    def _find_own(self) -> int | None:
        """The browser running with this profile, or None: the person's, under the same name, never."""
        from AppKit import NSRunningApplication
        bid = self._bundle_id()
        apps = NSRunningApplication.runningApplicationsWithBundleIdentifier_(bid) if bid else []
        first = self._own_args()
        marker = " ".join(first[:2]) if first[0] == "-profile" else first[0]      # the argument naming the profile
        for a in apps or []:
            pid = int(a.processIdentifier())
            try:
                args = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True,
                                      timeout=5).stdout
            except (OSError, subprocess.SubprocessError):
                continue
            if marker in args:
                return pid
        return None

    def _own_args(self) -> list[str]:
        return own_args(own_browser(self.name) or "firefox", Path(self.profile))

    def _bundle_id(self) -> str | None:
        if self.flag == "-b":
            return self.name
        if not hasattr(self, "_bid"):
            self._bid = bundle_id_for_name(self.name)
        return self._bid

    def _launch(self, wait_s: float) -> int:
        end = time.monotonic() + wait_s
        cmd = ["open", "-g", self.flag, self.name]                           # -g: not in front
        if self.profile is not None:                                         # -n: a new process, not the person's
            cmd = ["open", "-n", "-g", self.flag, self.name, "--args", *self._own_args()]
            (Path(self.profile) / "DevToolsActivePort").unlink(missing_ok=True)       # Chrome's, from a past run
        try:
            r = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=max(0.5, min(30.0, wait_s)))
        except subprocess.TimeoutExpired:
            raise DesktopStartError(f"{self.name} did not open within {wait_s:g} s") from None
        if r is not None and getattr(r, "returncode", 0) != 0:                # no such app: say so now, not in 30 s
            why = (getattr(r, "stderr", "") or "").strip().splitlines()
            raise DesktopStartError(f"{self.name} could not be opened: {why[-1] if why else 'is it installed?'}")
        while time.monotonic() < end:
            if pid := self._find():
                self.launched = True
                self.window_until = end          # a cold start: its first window may come seconds after the process
                return pid
            _pump(0.2)
        raise DesktopStartError(f"{self.name} did not open within {wait_s:g} s (is it installed?)")

    def unhide(self) -> bool:
        """Show the app again if it was hidden (cmd+H), without bringing it to the front. True if it was hidden."""
        from AppKit import NSRunningApplication
        a = NSRunningApplication.runningApplicationWithProcessIdentifier_(self.pid)
        if a is not None and a.isHidden():
            a.unhide()
            return True
        return False

    def reopen(self) -> None:
        """Ask the app for a window, as clicking its Dock icon would, without bringing it to the front. Not for a
        browser of its own: `open` would ask the person's."""
        if self.profile is not None:
            return
        subprocess.run(["open", "-g", self.flag, self.name], capture_output=True,
                       timeout=30)

    def windows(self) -> list[dict]:
        """The app's on-screen windows, front to back: {"id", "x", "y", "w", "h", "layer", "name"}."""
        q = self.Q
        info = q.CGWindowListCopyWindowInfo(q.kCGWindowListOptionOnScreenOnly, q.kCGNullWindowID) or []
        out = []
        for w in info:
            if w.get("kCGWindowOwnerPID") != self.pid or w.get("kCGWindowAlpha", 1) <= 0:
                continue
            b = w.get("kCGWindowBounds") or {}
            out.append({"id": int(w["kCGWindowNumber"]), "x": float(b.get("X", 0)), "y": float(b.get("Y", 0)),
                        "w": float(b.get("Width", 0)), "h": float(b.get("Height", 0)),
                        "layer": int(w.get("kCGWindowLayer", 0)), "name": str(w.get("kCGWindowName") or "")})
        return out

    API_WAIT_S = 3.0          # longer than this, and macOS's window capture is stalled (it gives up only after 30 s)
    API_OFF_S = 300.0         # then use `screencapture` for this long before trying the API again

    def capture(self, ids: list[int], rect: tuple[float, float, float, float]) -> bytes:
        """PNG of windows `ids` composited in `rect` (screen points), one pixel per point, other apps left out.
        `ids` is the window first, then what is on top of it (menus, popovers), front to back.

        macOS's window capture can stall for 30 s and return nothing while its capture service is busy (seen with a
        screen recorder running and several captures at once), while `screencapture` still works. So the API call
        gets API_WAIT_S, and after a stall the front window is taken with `screencapture` for API_OFF_S.

        On macOS 26 it can also return an all-black image instead of failing once anything records the screen, and
        the model then works blind. A black image is checked once with `screencapture`: if that shows the window,
        the API is treated as stalled; if it is black too, the window really is black (a dark video, a game's black
        screen) and the image stands."""
        q = self.Q
        if not hasattr(self, "_api_off_until"):        # a stall another Legato process saw in the last minutes
            self._api_off_until = time.monotonic() + max(0.0, _stall_left(self.API_OFF_S))
        if time.monotonic() >= self._api_off_until:
            # the API draws the first window in its list on top: what covers the window goes first, or it is hidden
            img = _within(self.API_WAIT_S, lambda: q.CGWindowListCreateImageFromArray(
                q.CGRectMake(*rect), ids[1:] + ids[:1],
                q.kCGWindowImageBoundsIgnoreFraming | q.kCGWindowImageNominalResolution))
            if img is not None:
                png = _cg_png(img)
                if not _black(png):
                    return png
                other = self._screencapture(ids, rect)
                if other is None or _black(other):
                    return png
                self._api_off_until = time.monotonic() + self.API_OFF_S
                _note_stall()
                return other
            self._api_off_until = time.monotonic() + self.API_OFF_S
            _note_stall()
        png = self._screencapture(ids, rect)
        if png is None:
            raise DesktopError("the window could not be captured: check Screen Recording for this app in System "
                               "Settings; if it is on, macOS's screen capture is busy (quit other screen recorders) "
                               "or needs a restart")
        return png

    def _screencapture(self, ids: list[int], rect: tuple[float, float, float, float]) -> bytes | None:
        """The front window `ids[0]` at `rect` with `screencapture`, told which of the app's windows could hold it."""
        x, y, w, h = rect
        hosts = [(v["x"], v["y"], v["w"], v["h"]) for v in self.windows()
                 if v["layer"] == 0 and v["id"] != ids[0] and v["x"] <= x and v["y"] <= y
                 and v["x"] + v["w"] >= x + w and v["y"] + v["h"] >= y + h]
        return _screencapture(ids[0], rect, hosts, self.scale_at(x + w / 2, y + h / 2) if hosts else None)

    def scale_at(self, x: float, y: float) -> float | None:
        """Pixels per point of the display at screen point (x, y), or None."""
        q = self.Q
        try:
            err, displays, n = q.CGGetDisplaysWithPoint(q.CGPointMake(x, y), 1, None, None)
            if err or not n:
                return None
            mode = q.CGDisplayCopyDisplayMode(displays[0])
            return q.CGDisplayModeGetPixelWidth(mode) / q.CGDisplayModeGetWidth(mode)
        except Exception:  # noqa: BLE001 - then the image is taken as it comes
            return None

    def front_pid(self) -> int | None:
        q = self.Q
        info = q.CGWindowListCopyWindowInfo(q.kCGWindowListOptionOnScreenOnly, q.kCGNullWindowID) or []
        return next((w.get("kCGWindowOwnerPID") for w in info
                     if w.get("kCGWindowLayer") == 0 and w.get("kCGWindowAlpha", 1) > 0), None)

    def activate(self, pid: int) -> None:
        """Bring the app with `pid` back to the front: the person's app, after this one took the front."""
        from AppKit import NSRunningApplication
        a = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
        bundle = a.bundleIdentifier() if a is not None else None
        if bundle:
            subprocess.run(["open", "-b", bundle], capture_output=True, timeout=10)

    def open_url(self, url: str) -> None:
        """Open `url` in this app (a browser) without asking for the front. Some browsers (Chrome) take it anyway:
        BackgroundEnv gives it back."""
        if self.profile is not None:
            raise DesktopError(f"the URL could not be loaded in Legato's own {self.name} window (`open` would send it "
                               f"to your {self.name})")
        result = subprocess.run(["open", "-g", self.flag, self.name, url], capture_output=True, timeout=30)
        if result.returncode:
            raise DesktopError(f"macOS could not open the URL in {self.name} (open exited {result.returncode})")

    def pointer(self) -> tuple[float, float]:
        p = self.Q.CGEventGetLocation(self.Q.CGEventCreate(None))
        return (p.x, p.y)

    # ------------------------------------------------------------ keys
    def key(self, code: int, flags: int = 0, char: str | None = None) -> None:
        """One key press posted to the app only. With `char`, the event carries that text (any Unicode)."""
        q = self.Q
        for down in (True, False):
            ev = q.CGEventCreateKeyboardEvent(None, code, down)
            q.CGEventSetFlags(ev, flags)
            if char is not None:
                q.CGEventKeyboardSetUnicodeString(ev, len(char), char)
            q.CGEventPostToPid(self.pid, ev)
        time.sleep(0.004)

    # ------------------------------------------------------------ Accessibility
    def element_at(self, x: float, y: float) -> Any:
        err, el = self.AS.AXUIElementCopyElementAtPosition(self.app, x, y, None)
        return el if err == 0 else None

    def attr(self, el: Any, name: str) -> Any:
        err, v = self.AS.AXUIElementCopyAttributeValue(el, name, None)
        return v if err == 0 else None

    def attrs(self, el: Any, names: list[str]) -> dict:
        """Several attributes in one round trip (a walk over a web page is mostly these). Missing ones are left out."""
        AS = self.AS
        err, vals = AS.AXUIElementCopyMultipleAttributeValues(el, names, 0, None)
        if err != 0 or vals is None:
            return {}
        return {n: v for n, v in zip(names, vals) if v is not None
                and not (isinstance(v, AS.AXValueRef) and AS.AXValueGetType(v) == AS.kAXValueAXErrorType)}

    def settable(self, el: Any, name: str) -> bool:
        err, ok = self.AS.AXUIElementIsAttributeSettable(el, name, None)
        return err == 0 and bool(ok)

    def set(self, el: Any, name: str, value: Any) -> bool:
        if name == "AXSelectedTextRange":
            import CoreFoundation as CF
            value = self.AS.AXValueCreate(self.AS.kAXValueCFRangeType, CF.CFRangeMake(*value))
        return self.AS.AXUIElementSetAttributeValue(el, name, value) == 0

    def actions(self, el: Any) -> list[str]:
        err, names = self.AS.AXUIElementCopyActionNames(el, None)
        return list(names or []) if err == 0 else []

    def perform(self, el: Any, action: str) -> bool:
        return self.AS.AXUIElementPerformAction(el, action) == 0

    def index_at(self, el: Any, x: float, y: float) -> int | None:
        """The character index in a text element at screen point (x, y), or None (`self.why` says why)."""
        AS = self.AS
        try:
            pt = AS.AXValueCreate(AS.kAXValueCGPointType, self.Q.CGPointMake(float(x), float(y)))
            err, v = AS.AXUIElementCopyParameterizedAttributeValue(el, "AXRangeForPosition", pt, None)
            if err != 0 or v is None:
                self.why = f"AXRangeForPosition: error {err}"
                return None
            ok, r = AS.AXValueGetValue(v, AS.kAXValueCFRangeType, None)
            if not ok:
                self.why = "AXRangeForPosition: no range"
                return None
            return int(r.location if hasattr(r, "location") else r[0])
        except Exception as e:  # noqa: BLE001 - an app without it: the click focuses the field only
            self.why = f"AXRangeForPosition: {e!r}"
            return None

    def frame(self, el: Any) -> tuple[float, float, float, float] | None:
        p, s = self.attr(el, "AXPosition"), self.attr(el, "AXSize")
        if p is None or s is None:
            return None
        ok1, pt = self.AS.AXValueGetValue(p, self.AS.kAXValueCGPointType, None)
        ok2, sz = self.AS.AXValueGetValue(s, self.AS.kAXValueCGSizeType, None)
        return (pt.x, pt.y, sz.width, sz.height) if ok1 and ok2 else None

    def scroll_bar(self, el: Any, vertical: bool) -> Any:
        return self.attr(el, "AXVerticalScrollBar" if vertical else "AXHorizontalScrollBar")

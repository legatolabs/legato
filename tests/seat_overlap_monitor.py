"""Read-only measurements for the opt-in macOS seat overlap test."""
from datetime import datetime
from pathlib import Path
import sys
import threading
import time
from urllib.parse import unquote, urlsplit


def _display_for_window(rect, displays):
    x, y, width, height = rect
    if width <= 0 or height <= 0:
        return None
    matches = [did for did, (sx, sy, sw, sh) in displays.items()
               if sx <= x and sy <= y and x + width <= sx + sw and y + height <= sy + sh]
    return matches[0] if len(matches) == 1 else None


# WindowServer's full window list kept one closed Safari worker window,
# off screen, for minutes after every live run, while Safari's own Accessibility list no longer had it. These two
# helpers tell that trace from a window that is still open.
def _ax_window_frames(ax, pid):
    """Frames (x, y, w, h) of the app's windows in its own Accessibility list. None when they cannot be read."""
    error, wins = ax.AXUIElementCopyAttributeValue(ax.AXUIElementCreateApplication(pid), "AXWindows", None)
    if error:
        return None
    frames = []
    for win in wins or []:
        e1, position = ax.AXUIElementCopyAttributeValue(win, "AXPosition", None)
        e2, size = ax.AXUIElementCopyAttributeValue(win, "AXSize", None)
        if e1 or e2 or position is None or size is None:
            return None
        ok1, point = ax.AXValueGetValue(position, ax.kAXValueCGPointType, None)
        ok2, extent = ax.AXValueGetValue(size, ax.kAXValueCGSizeType, None)
        if not (ok1 and ok2):
            return None
        frames.append((point.x, point.y, extent.width, extent.height))
    return frames


def _closed_but_listed(rect, visible, frames):
    """Offscreen entry without a matching AX frame in this test's ordinary Space.

    AX can omit open windows on another Space, so this observation applies only while the test stays on its Space.
    """
    return not visible and not any(all(abs(a - b) <= 2 for a, b in zip(rect, frame)) for frame in frames)


# PATCH: the reconfiguration callback delivered nothing in two live runs although WindowServer logged every
# connect and removal, so the monitor also reads those log lines. They include a display that came and went
# between two snapshots, which is what the callback was for.
_WINDOWSERVER_DISPLAYS = ('process == "WindowServer" AND (eventMessage CONTAINS "CGXVirtualDisplayCreate) using" '
                          'OR eventMessage CONTAINS "enter VirtualDisplay(CGXVirtualDisplayDestroy)")')


def _parse_display_log(text):
    import re
    events = []
    for line in text.splitlines():
        found = re.search(r"displayID=0x([0-9a-fA-F]+)", line)
        if not found or "WindowServer" not in line:
            continue
        if "CGXVirtualDisplayCreate) using" in line:
            events.append({"kind": "added", "display_id": int(found.group(1), 16)})
        elif "enter VirtualDisplay(CGXVirtualDisplayDestroy)" in line:
            events.append({"kind": "removed", "display_id": int(found.group(1), 16)})
    return events


def _file_url_matches(url, document):
    parsed = urlsplit(str(url))
    return (parsed.scheme == "file" and parsed.netloc in ("", "localhost")
            and Path(unquote(parsed.path)).resolve() == document)


class _MacSource:
    def __init__(self, document):
        if sys.platform != "darwin":
            raise RuntimeError("The live seat observer requires macOS")
        import ApplicationServices as AX
        import CoreFoundation as CF
        import Quartz
        from AppKit import NSRunningApplication, NSWorkspace
        import objc

        self.ax, self.q, self.cf = AX, Quartz, CF
        self.apps, self.workspace = NSRunningApplication, NSWorkspace.sharedWorkspace()
        self.pool = objc.autorelease_pool
        if not AX.AXIsProcessTrusted() or not Quartz.CGPreflightScreenCaptureAccess():
            raise RuntimeError("The observer host needs Accessibility and Screen Recording access")
        textedit = self.apps.runningApplicationsWithBundleIdentifier_("com.apple.TextEdit")
        if len(textedit or []) != 1:
            raise RuntimeError("Open the prepared blank text file in one running TextEdit process")
        self.pid = int(textedit[0].processIdentifier())
        self.app = AX.AXUIElementCreateApplication(self.pid)
        self.document = document.resolve(strict=True)
        if self.document.suffix.lower() != ".txt" or not self.document.is_file():
            raise RuntimeError("Provide the path of the prepared plain text document")
        self.window = self._attr(self.app, "AXFocusedWindow")
        self.field = self._attr(self.app, "AXFocusedUIElement")
        if (self._attr(self.field, "AXRole") != "AXTextArea"
                or not _file_url_matches(self._attr(self.window, "AXDocument"), self.document)
                or self._attr(self.field, "AXWindow") != self.window):
            raise RuntimeError("Focus the text area in the prepared TextEdit document")

    def _attr(self, element, name):
        error, value = self.ax.AXUIElementCopyAttributeValue(element, name, None)
        if error or value is None:
            raise RuntimeError(f"Accessibility could not read {name} (error {error})")
        return value

    def _field_is_focused(self):
        return (self._attr(self.app, "AXFocusedWindow") == self.window
                and self._attr(self.app, "AXFocusedUIElement") == self.field
                and _file_url_matches(self._attr(self.window, "AXDocument"), self.document))

    def focus(self):
        with self.pool():
            if self._attr(self.app, "AXFrontmost"):
                return self.pid, self._field_is_focused()
            front = self.workspace.frontmostApplication()
            if front is not None:
                pid = int(front.processIdentifier())
                if pid != self.pid and self._attr(self.ax.AXUIElementCreateApplication(pid), "AXFrontmost"):
                    return pid, False
            return None, False

    def focus_detail(self):
        """PATCH: what had the focus instead, for a sample where TextEdit was in front but the field check failed.
        Roles and yes/no answers only; no titles or text."""
        def get(element, name):
            if element is None:
                return None
            error, value = self.ax.AXUIElementCopyAttributeValue(element, name, None)
            return None if error or value is None else value
        with self.pool():
            window, element = get(self.app, "AXFocusedWindow"), get(self.app, "AXFocusedUIElement")
            url = get(self.window, "AXDocument")
            return {"window_is_document": window == self.window, "window_subrole": get(window, "AXSubrole"),
                    "element_is_field": element == self.field, "element_role": get(element, "AXRole"),
                    "document_url_readable": url is not None,
                    "document_url_matches": url is not None and _file_url_matches(url, self.document)}

    def live_safari_windows(self):
        """PATCH: Safari windows that are still open (see _closed_but_listed). None when that cannot be told."""
        q = self.q
        safari = self.apps.runningApplicationsWithBundleIdentifier_("com.apple.Safari")
        pids = {int(app.processIdentifier()) for app in (safari or [])}
        frames = []
        for pid in pids:
            listed = _ax_window_frames(self.ax, pid)
            if listed is None:
                return None
            frames.extend(listed)
        windows = q.CGWindowListCopyWindowInfo(q.kCGWindowListOptionAll, q.kCGNullWindowID)
        if not windows:
            return None
        live = set()
        for w in windows:
            if w["kCGWindowOwnerPID"] in pids and w["kCGWindowLayer"] == 0:
                bounds = w["kCGWindowBounds"]
                rect = tuple(bounds[key] for key in ("X", "Y", "Width", "Height"))
                if not _closed_but_listed(rect, bool(w.get("kCGWindowIsOnscreen", False)), frames):
                    live.add(int(w["kCGWindowNumber"]))
        return live

    def logged_display_events(self, since):
        """PATCH: virtual display connects and removals in WindowServer's log since `since` (epoch seconds), in
        order. None when the log cannot be read."""
        import subprocess
        start = datetime.fromtimestamp(since).strftime("%Y-%m-%d %H:%M:%S")
        try:
            done = subprocess.run(["/usr/bin/log", "show", "--start", start, "--style", "compact", "--predicate",
                                   _WINDOWSERVER_DISPLAYS], capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired):
            return None
        return None if done.returncode else _parse_display_log(done.stdout)

    def _require_field(self):
        if self.focus() != (self.pid, True):
            raise RuntimeError("The dedicated TextEdit document must have keyboard focus")

    def field_length(self):
        self._require_field()
        count = int(self._attr(self.field, "AXNumberOfCharacters"))
        if count < 0:
            raise RuntimeError("Invalid TextEdit character count")
        return count

    def has_marker(self, marker):
        if self.field_length() != len(marker):
            return False
        # Only ask for the marker-sized prefix of the originally verified field.
        ax = self.ax
        span = ax.AXValueCreate(ax.kAXValueCFRangeType, self.cf.CFRangeMake(0, len(marker)))
        error, prefix = ax.AXUIElementCopyParameterizedAttributeValue(
            self.field, "AXStringForRange", span, None)
        if error or prefix is None:
            raise RuntimeError(f"TextEdit could not verify the typed marker (AX error {error})")
        return prefix == marker

    def key_downs(self):
        q = self.q
        return int(q.CGEventSourceCounterForEventType(q.kCGEventSourceStateHIDSystemState, q.kCGEventKeyDown))

    def pump(self):
        # asyncio owns the main thread. Dispatch pending Cocoa/CG notifications
        # without blocking it. Bound the work if some unrelated source stays busy.
        cf = self.cf
        for _ in range(16):
            if cf.CFRunLoopRunInMode(cf.kCFRunLoopDefaultMode, 0., True) != cf.kCFRunLoopRunHandledSource:
                break

    def subscribe(self, record):
        q = self.q
        def callback(display, flags, _):
            if flags & q.kCGDisplayBeginConfigurationFlag:
                return
            if flags & q.kCGDisplayAddFlag:
                record("added", int(display))
            if flags & q.kCGDisplayRemoveFlag:
                record("removed", int(display))
        error = q.CGDisplayRegisterReconfigurationCallback(callback, None)
        if error:
            raise RuntimeError(f"Display reconfiguration callback unavailable (CG error {error})")

        def unsubscribe():
            try:
                self.pump()
            finally:
                error = q.CGDisplayRemoveReconfigurationCallback(callback, None)
                if error:
                    raise RuntimeError(f"Could not remove the display observer (CG error {error})")
        return unsubscribe

    def snapshot(self):
        self.pump()
        q = self.q
        error, ids, count = q.CGGetOnlineDisplayList(128, None, None)
        if error or not count or count >= 128 or len(ids) != count:
            raise RuntimeError("Cannot enumerate the online displays")
        displays = {}
        for did in ids:
            bounds = q.CGDisplayBounds(did)
            displays[int(did)] = (bounds.origin.x, bounds.origin.y, bounds.size.width, bounds.size.height)
        safari = self.apps.runningApplicationsWithBundleIdentifier_("com.apple.Safari")
        pids = {int(app.processIdentifier()) for app in (safari or [])}
        windows = q.CGWindowListCopyWindowInfo(q.kCGWindowListOptionAll, q.kCGNullWindowID)
        if not windows or not any(w["kCGWindowOwnerPID"] == self.pid and w["kCGWindowLayer"] == 0
                                  for w in windows):
            raise RuntimeError("WindowServer inventory is missing the prepared TextEdit window")
        if any(w.get("kCGWindowOwnerName") == "Safari" and w["kCGWindowOwnerPID"] not in pids
               for w in windows):
            raise RuntimeError("Could not establish the identity of every reported Safari process")
        result = {}
        for w in windows:
            if w["kCGWindowOwnerPID"] not in pids or w["kCGWindowLayer"] != 0:
                continue
            wid = int(w["kCGWindowNumber"])
            result[wid] = None  # Offscreen, spanning or mirrored windows have no unique visible display.
            if w.get("kCGWindowIsOnscreen", False):
                bounds = w["kCGWindowBounds"]
                rect = tuple(bounds[key] for key in ("X", "Y", "Width", "Height"))
                result[wid] = _display_for_window(rect, displays)
        return {"online_display_ids": sorted(displays), "safari_windows": result}


class SeatMonitor:
    """Sample the original TextEdit window and count actual CG display notifications.

    Prepare an empty, saved .txt document with its caret focused in TextEdit. Use a
    new ASCII marker. The operator types it between begin_overlap and end_overlap.
    HID key-down counts corroborate input but do not identify a keyboard or user.
    """
    def __init__(self, document: Path, marker: str, *, interval=0.025, source=None):
        if not marker.isascii() or not marker.isprintable() or not 1 <= len(marker) <= 128:
            raise ValueError("Use a printable ASCII marker of 1 to 128 characters")
        if interval <= 0:
            raise ValueError("A positive sample interval is required")
        self.document, self.marker, self.interval = document, marker, interval
        self.source = source
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._events = []
        self._samples = self._foreign = self._unknown = self._focus_errors = 0
        self._last_time = self._max_gap = self._finished = None
        self._overlap_start_keys = None
        self._marker_observed = self._overlap_keys = None
        self._focus_details, self._first_sample, self._started_wall = [], None, None   # PATCH

    def __enter__(self):
        # PATCH: where the WindowServer log is read from. Not time.time(): a unit test replaces this module's time.
        self._started_wall = datetime.now().timestamp()
        if self.source is None:
            self.source = _MacSource(Path(self.document))
        if self.source.field_length() != 0:
            raise RuntimeError("Start with an empty, focused, dedicated TextEdit document")
        self._unsubscribe = self.source.subscribe(self._record_event)
        try:
            self.baseline = self.snapshot()
            self._sample()
            self._worker = threading.Thread(target=self._watch, name="seat-focus-observer", daemon=True)
            self._worker.start()
        except BaseException:
            self._unsubscribe()
            raise
        return self

    def __exit__(self, *_):
        self._stop.set()
        try:
            self._worker.join(5)
            if self._worker.is_alive():
                raise RuntimeError("Foreground sampling stalled")
        finally:
            with self._lock:
                self._finished = time.monotonic()
            self._unsubscribe()

    def _record_event(self, kind, did):
        with self._lock:
            self._events.append({"kind": kind, "display_id": did})

    def _watch(self):
        while not self._stop.wait(self.interval):
            self._sample()

    def _sample(self):
        try:
            pid, field = self.source.focus()
        except Exception:  # An unreadable sample is recorded and the acceptance must fail.
            pid, field = None, False
        now = time.monotonic()
        detail = None
        describe = getattr(self.source, "focus_detail", None)
        if describe and pid == self.source.pid and not field and len(self._focus_details) < 40:   # PATCH
            try:
                detail = describe()
            except Exception as error:  # the sample is already counted as a focus error
                detail = {"detail_error": type(error).__name__}
        with self._lock:
            if self._first_sample is None:
                self._first_sample = now
            if detail is not None:
                self._focus_details.append({"t_s": round(now - self._first_sample, 3),
                                            "during_overlap": self._overlap_start_keys is not None
                                            and self._marker_observed is None, **detail})
            self._samples += 1
            self._foreign += int(pid is not None and pid != self.source.pid)
            self._unknown += int(pid is None)
            self._focus_errors += int(not field)
            if self._last_time is not None:
                self._max_gap = max(self._max_gap or 0., now - self._last_time)
            self._last_time = now

    def snapshot(self):
        return self.source.snapshot()

    def waiters(self):
        from legato.display_helper import _Shared
        client = _Shared()
        try:
            return (client.status() or {}).get("waiters")
        finally:
            client.leave()

    def begin_overlap(self):
        if self._overlap_start_keys is not None:
            raise RuntimeError("This monitor has already started an overlap measurement")
        if self.source.field_length() != 0:
            raise RuntimeError("TextEdit must still be empty when overlap starts")
        self._overlap_start_keys = self.source.key_downs()

    def marker_length(self):
        if self._overlap_start_keys is None or self._marker_observed is not None:
            raise RuntimeError("No active overlap measurement")
        return self.source.field_length()

    def marker_ready(self):
        if self._overlap_start_keys is None or self._marker_observed is not None:
            raise RuntimeError("No active overlap measurement")
        return bool(self.source.has_marker(self.marker))

    def end_overlap(self):
        if self._overlap_start_keys is None or self._marker_observed is not None:
            raise RuntimeError("No active overlap measurement")
        self._overlap_keys = self.source.key_downs() - self._overlap_start_keys
        if self._overlap_keys < 0:
            raise RuntimeError("HID event counters reset during overlap")
        self._marker_observed = self.marker_ready()

    def live_windows(self):
        """PATCH: Safari windows still open, or None when the source cannot tell (then use the snapshot)."""
        check = getattr(self.source, "live_safari_windows", None)
        return check() if check else None

    def report(self):
        if self._finished is None:
            self.source.pump()  # A dispatched callback also needs _lock.
        # PATCH: read the log before taking the lock. It takes a second or two, and the sampler needs the lock.
        reader = getattr(self.source, "logged_display_events", None)
        logged = reader(self._started_wall) if reader and self._started_wall is not None else None
        with self._lock:
            gap = self._max_gap
            if self._last_time is not None:
                end = self._finished if self._finished is not None else time.monotonic()
                gap = max(gap or 0., end - self._last_time)
            result = {"foreground_samples": self._samples, "foreign_front_samples": self._foreign,
                      "unknown_front_samples": self._unknown, "focus_errors": self._focus_errors,
                      "foreground_pid": self.source.pid, "max_sample_gap_s": gap,
                      "overlap_marker_observed": self._marker_observed, "overlap_key_downs": self._overlap_keys,
                      "display_event_source": "CGDisplayRegisterReconfigurationCallback",
                      "display_events": [e.copy() for e in self._events]}
            if self._focus_details:
                result["focus_error_details"] = [d.copy() for d in self._focus_details]
            if logged is not None:
                result["callback_display_events"] = result["display_events"]
                result["display_events"] = logged
                result["display_event_source"] = "WindowServer log (virtual display create and destroy)"
            return result

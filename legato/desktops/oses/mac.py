"""This computer's screen on macOS: key and click events with explicit flags and counts (Quartz), the window
list, and bringing a window to the front."""
from __future__ import annotations

import subprocess
import time
from typing import Any, Callable



class MacKeys:
    """Key presses on macOS as events that carry their own modifier flags.

    pyautogui holds a modifier down with one event and presses the key with another, trusting the system to
    combine them. On macOS that state can go wrong for the rest of the session (after cmd+End, no later cmd
    shortcut arrived: cmd+v typed nothing or a plain "v"). An event with explicit flags depends on no earlier
    event, and a plain key press clears whatever was left over."""
    MODS = {"command": "kCGEventFlagMaskCommand", "cmd": "kCGEventFlagMaskCommand", "shift": "kCGEventFlagMaskShift",
            "alt": "kCGEventFlagMaskAlternate", "option": "kCGEventFlagMaskAlternate",
            "ctrl": "kCGEventFlagMaskControl", "control": "kCGEventFlagMaskControl"}

    CODES = {"kCGEventFlagMaskCommand": 55, "kCGEventFlagMaskShift": 56, "kCGEventFlagMaskAlternate": 58,
             "kCGEventFlagMaskControl": 59}               # the left-hand modifier keys

    def __init__(self, quartz: Any = None, mapping: dict | None = None):
        if quartz is None:
            import Quartz as quartz  # pyautogui's own dependency on macOS
            from pyautogui import _pyautogui_osx as osx
            mapping = osx.keyboardMapping
        self.q, self.map = quartz, mapping or {}

    def hold(self, names: list[str], down: bool) -> None:
        """Press (or release) modifier keys themselves, for a click made while they are down. A mouse event that
        only carries the flag left the modifier on for later clicks; a key event for the modifier does not."""
        flags = 0
        for n in names:
            flags |= getattr(self.q, self.MODS[n])
        for n in names:
            ev = self.q.CGEventCreateKeyboardEvent(None, self.CODES[self.MODS[n]], down)
            self.q.CGEventSetFlags(ev, flags if down else 0)
            self.q.CGEventPost(self.q.kCGHIDEventTap, ev)
            time.sleep(0.05)

    def chord(self, names: list[str]) -> bool:
        """Press the keys in `names` with its modifiers held. False if a key has no code here (the caller falls
        back to pyautogui)."""
        flags, keys = 0, []
        for n in names:
            if n in self.MODS:
                flags |= getattr(self.q, self.MODS[n])
            else:
                keys.append(n)
        if not keys or any(self.map.get(k) is None for k in keys):
            return False
        used = [n for n in names if n in self.MODS]
        for k in keys:
            extra = self.q.kCGEventFlagMaskShift if len(k) == 1 and (k.isupper() or k in '~!@#$%^&*()_+{}|:"<>?') else 0
            if extra and "shift" not in used:
                used.append("shift")
            for down in (True, False):
                ev = self.q.CGEventCreateKeyboardEvent(None, self.map[k], down)
                self.q.CGEventSetFlags(ev, flags | extra)
                self.q.CGEventPost(self.q.kCGHIDEventTap, ev)
                time.sleep(0.01)
        if used:
            # The key-up above still carries the flags, and the system keeps them for every later mouse event:
            # after cmd+v (how text is typed) the next click was a cmd+click. Release the modifiers themselves.
            self.hold(used, False)
        return True


class MacMouse:
    """Double and triple clicks on macOS as events that carry their click count.

    pyautogui's multi-click sends plain clicks and trusts the system to count them. In practice Finder then sees
    separate single clicks (a folder is selected, never opened). An event with kCGMouseEventClickState set is a
    double click whatever the timing."""

    def __init__(self, quartz: Any = None):
        if quartz is None:
            import Quartz as quartz
        self.q = quartz

    def click(self, x: float, y: float, count: int) -> None:
        q = self.q
        for n in range(1, count + 1):
            for kind in (q.kCGEventLeftMouseDown, q.kCGEventLeftMouseUp):
                ev = q.CGEventCreateMouseEvent(None, kind, (x, y), q.kCGMouseButtonLeft)
                q.CGEventSetIntegerValueField(ev, q.kCGMouseEventClickState, n)
                q.CGEventPost(q.kCGHIDEventTap, ev)
                time.sleep(0.03)


def no_dock_icon() -> bool:
    """Take this process out of the Dock. A Python that macOS treats as an app (Homebrew's and python.org's framework
    builds) gets a Dock icon once it drives the mouse and keyboard, and the icon keeps animating, so the screen never
    holds still and every wait runs to its cap (68% of actions on the macOS task VMs). The driver needs no icon, menu
    or window. Returns whether it could (AppKit is there whenever pyautogui runs on a Mac)."""
    try:
        import AppKit
        app = AppKit.NSApplication.sharedApplication()
        return bool(app.setActivationPolicy_(AppKit.NSApplicationActivationPolicyProhibited))
    except Exception:  # noqa: BLE001 - no AppKit: nothing to hide
        return False


def front_windows(quartz: Any) -> tuple[int | None, list[dict]]:
    """(pid, its on-screen windows) of the app in front: the owner of the topmost ordinary window (layer 0), with all
    of that app's windows, its menus and sheets included. Read from the window list, which is current in any process;
    NSWorkspace's frontmost app only updates in a process that runs an AppKit run loop."""
    info = quartz.CGWindowListCopyWindowInfo(quartz.kCGWindowListOptionOnScreenOnly, quartz.kCGNullWindowID) or []
    pid = next((w.get("kCGWindowOwnerPID") for w in info
                if w.get("kCGWindowLayer") == 0 and w.get("kCGWindowAlpha", 1) > 0), None)
    return pid, [w for w in info if pid is not None and w.get("kCGWindowOwnerPID") == pid]


MAC_WINDOWS = """set out to ""
tell application "System Events"
  repeat with p in (every application process whose background only is false)
    set n to name of p
    set ws to {}
    try
      set ws to name of every window of p
    end try
    if ws is {} then set ws to {""}
    repeat with w in ws
      try
        set out to out & n & tab & (w as text) & linefeed
      on error
        set out to out & n & tab & linefeed
      end try
    end repeat
  end repeat
end tell
return out"""


MAC_RAISE = """on run argv
  tell application "System Events" to tell process (item 1 of argv)
    perform action "AXRaise" of (first window whose name is (item 2 of argv))
  end tell
end run"""


def mac_windows(timeout_s: float = 5.0) -> list[tuple[str, str]]:
    """(app, window title) for each window of the apps in the Dock, and (app, "") for an app with none. Without
    System Events (no Automation permission), the apps alone."""
    try:
        r = subprocess.run(["osascript", "-e", MAC_WINDOWS], capture_output=True, text=True, timeout=timeout_s)
        if r.returncode == 0 and r.stdout.strip():
            return [(a, w.strip()) for a, _, w in (ln.partition("\t") for ln in r.stdout.splitlines()) if a]
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        from AppKit import NSWorkspace
        return [(str(a.localizedName()), "") for a in NSWorkspace.sharedWorkspace().runningApplications()
                if a.activationPolicy() == 0 and a.localizedName()]
    except Exception:  # noqa: BLE001 - no AppKit: nothing to list
        return []


def mac_front() -> str | None:
    """The name of the app in front (macOS)."""
    try:
        asn = subprocess.run(["lsappinfo", "front"], capture_output=True, text=True, timeout=5).stdout.strip()
        out = subprocess.run(["lsappinfo", "info", "-only", "name", asn], capture_output=True, text=True,
                             timeout=5).stdout
        return out.split("=", 1)[1].strip().strip('"') or None
    except (OSError, subprocess.SubprocessError, IndexError):
        return None


def mac_activate(app: str, wait_s: float = 2.0) -> bool:
    """Bring the running app named `app` to the front (AppleScript activate, else `open -a`); whether it is."""
    for cmd in (["osascript", "-e", f'tell application "{app.replace(chr(34), "")}" to activate'], ["open", "-a", app]):
        try:
            subprocess.run(cmd, capture_output=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            continue
        t = time.monotonic()
        while time.monotonic() - t < wait_s:
            if (mac_front() or "").lower() == app.lower():
                return True
            time.sleep(0.1)
    return False


def mac_focus(title: str, activate: Callable[[str], bool] | None = None,
              windows: Callable[[], list[tuple[str, str]]] | None = None) -> str:
    """focus_window on a Mac: bring the app (or the app of the window) that `title` names to the front, then raise
    that window through System Events (at most 5 s)."""
    entries = (windows or mac_windows)()
    hit = pick_window(title, entries)
    if hit is None:
        listed = ", ".join(f"{a}: {w}" if w else a for a, w in entries[:40]) or "(none could be listed)"
        return f"not found: {title}; open windows: {listed}"
    app, win = hit
    if not (activate or mac_activate)(app):
        return f"could not bring {app} to the front"
    if win:
        try:
            raised = subprocess.run(["osascript", "-e", MAC_RAISE, app, win], capture_output=True,
                                    timeout=5).returncode == 0
        except (OSError, subprocess.SubprocessError):
            raised = False
        if not raised:          # the app is in front, but maybe with another of its windows on top
            return f"could not raise the window {win} of {app}"
    return f"focused {app}" + (f": {win}" if win else "")


def pick_window(title: str, entries: list[tuple[str, str]]) -> tuple[str, str] | None:
    """The (app, window) `title` names: an app's name, then a window's title, exactly (any case), then as a part."""
    t = title.strip().lower()
    t = t[:-4] if t.endswith(".app") else t
    if not t:
        return None
    for test, by_window in ((lambda a, w: a.lower() == t, False), (lambda a, w: w.lower() == t, True),
                            (lambda a, w: t in a.lower(), False), (lambda a, w: t in w.lower(), True)):
        for a, w in entries:
            if (w or not by_window) and test(a, w):
                return (a, w if by_window else "")
    return None


def foreground() -> str | None:
    """The name of the app in front."""
    asn = subprocess.run(["lsappinfo", "front"], capture_output=True, text=True, timeout=2).stdout.strip()
    out = subprocess.run(["lsappinfo", "info", "-only", "name", asn], capture_output=True, text=True, timeout=2).stdout
    return out.split("=", 1)[1].strip().strip('"') or None


def prepare() -> None:
    """Before this screen is driven: no Dock icon for this process (no_dock_icon)."""
    no_dock_icon()


hide_terminal = None                         # the terminal stays: the agent works around it on a Mac
focus = None                                 # LocalEnv brings a Mac window forward itself (mac_focus)
CLEAR_LINE = ["ctrl", "u"]                   # what clears a line typed at a shell prompt


def primary(monitors: list[dict]) -> dict:
    return monitors[0]

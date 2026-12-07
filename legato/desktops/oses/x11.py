"""This computer's screen on Linux (X11): finding the display, typing < and > on any layout, and the terminal
window this program runs in, kept out of the agent's way."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
from typing import Any, Callable

from legato.desktops import focus as focus_module


def _type_x11_angles(gui: Any, text: str) -> None:
    """Use the dedicated X11 angle-bracket key when the active layout produces < unshifted and > with Shift."""
    from Xlib import X

    # Use the same display and keycode as the input backend, even if the process's DISPLAY changed.
    backend = getattr(gui, "platformModule", None)
    conn = getattr(backend, "_display", None)
    mapping = getattr(backend, "keyboardMapping", {})
    code, shift = mapping.get("<"), mapping.get("shift")
    if conn is None or not code or not shift:
        gui.write(text, interval=0.005)
        return
    root = conn.screen().root
    # The first two XKB groups occupy adjacent unshifted/shifted pairs in the core keymap.
    group = (root.query_pointer().mask >> 13) & 3
    row = conn.get_keyboard_mapping(code, 1)[0]
    if group >= 2 or tuple(row[2 * group:2 * group + 2]) != (ord("<"), ord(">")):
        gui.write(text, interval=0.005)
        return
    for chunk in re.findall(r"[<>]|[^<>]+", text):
        if chunk not in ("<", ">"):
            gui.write(chunk, interval=0.005)
            continue
        gui.failSafeCheck()
        press_shift = chunk == ">" and not (root.query_pointer().mask & X.ShiftMask)
        if press_shift:
            conn.xtest_fake_input(X.KeyPress, shift)
        try:
            conn.xtest_fake_input(X.KeyPress, code)
            conn.xtest_fake_input(X.KeyRelease, code)
        finally:
            if press_shift:
                conn.xtest_fake_input(X.KeyRelease, shift)
            conn.sync()


def find_x11_display(env: dict | None = None, sockets: str = "/tmp/.X11-unix") -> dict[str, str]:
    """The X11 variables to add when they are missing: an MCP client may start Legato with a trimmed environment
    (Codex passes no DISPLAY or XAUTHORITY). DISPLAY: the only X server on this machine (its socket in
    /tmp/.X11-unix), none when there are several. XAUTHORITY: a display manager's cookie file (GDM keeps it in
    /run/user/UID/gdm), only when ~/.Xauthority is missing, else an empty one (os.devnull)."""
    env = os.environ if env is None else env
    add: dict[str, str] = {}
    if not env.get("DISPLAY"):
        try:
            found = sorted(n[1:] for n in os.listdir(sockets) if n[:1] == "X" and n[1:].isdigit())
        except OSError:
            found = []
        if len(found) == 1:
            add["DISPLAY"] = f":{found[0]}"
    if not env.get("XAUTHORITY") and not os.path.exists(os.path.join(env.get("HOME") or os.path.expanduser("~"),
                                                                     ".Xauthority")):
        uid = os.getuid() if hasattr(os, "getuid") else -1
        for f in (f"/run/user/{uid}/gdm/Xauthority", f"/run/user/{uid}/Xauthority"):
            if os.path.exists(f):
                add["XAUTHORITY"] = f
                break
        else:          # no cookie anywhere: a display with no access control (Xvfb, a container); python-xlib
            add["XAUTHORITY"] = os.devnull  # refuses to connect at all when ~/.Xauthority is missing
    return add


# WM_CLASS words of terminal emulators: the window in front is hidden only when it is one of these
_TERMINALS = ("terminal", "xterm", "konsole", "kitty", "alacritty", "wezterm", "tilix", "terminator", "urxvt",
              "rxvt", "foot", "ghostty", "warp", "tabby", "hyper", "guake", "yakuake", "st-256color", "terminology")


def _ancestors(pid: int) -> list[int]:
    out = []
    while pid > 1 and len(out) < 64:
        out.append(pid)
        try:
            with open(f"/proc/{pid}/stat") as f:
                pid = int(f.read().rpartition(")")[2].split()[1])
        except (OSError, ValueError, IndexError):
            break
    return out


def hide_x11_terminal() -> Callable[[], None]:
    """Linux (X11): minimise the terminal window this program runs in, as hide_console does on Windows, and give
    back a function that shows it again. The window is the one whose _NET_WM_PID is this process or a parent
    (GNOME Terminal, Konsole, xterm), else the terminal's WINDOWID, else the window in front when it is a terminal
    emulator (a terminal multiplexer hides the parent). None found, or no X server: nothing to do."""
    if not sys.platform.startswith("linux") or not os.environ.get("DISPLAY"):
        return lambda: None
    try:
        from Xlib import X, display, protocol
        d = display.Display()
        root = d.screen().root
        atom = d.intern_atom
        pids = set(_ancestors(os.getpid()))

        def prop(w, name):
            p = w.get_full_property(atom(name), X.AnyPropertyType)
            return p.value if p is not None else []

        win = None
        for wid in prop(root, "_NET_CLIENT_LIST"):
            w = d.create_resource_object("window", wid)
            pid = prop(w, "_NET_WM_PID")
            if len(pid) and int(pid[0]) in pids:
                win = w
                break
        if win is None and os.environ.get("WINDOWID", "").isdigit():
            win = d.create_resource_object("window", int(os.environ["WINDOWID"]))
        if win is None:
            active = prop(root, "_NET_ACTIVE_WINDOW")
            if len(active) and active[0]:
                w = d.create_resource_object("window", int(active[0]))
                cls = " ".join(w.get_wm_class() or ()).lower()
                if any(t in cls for t in _TERMINALS):
                    win = w
        if win is None:
            return lambda: None
        mask = X.SubstructureRedirectMask | X.SubstructureNotifyMask
        root.send_event(protocol.event.ClientMessage(window=win, client_type=atom("WM_CHANGE_STATE"),
                                                     data=(32, [3, 0, 0, 0, 0])), event_mask=mask)   # IconicState
        d.sync()
        # Wait until the window manager has minimised it and the screen has redrawn: the next screenshot is the
        # "before" a launch is compared with, and a terminal still fading out looked like the app appearing
        # (desktop_open returned an empty screen before the browser drew)
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline:
            state = prop(win, "WM_STATE")
            if len(state) and int(state[0]) == 3:
                break
            time.sleep(0.05)
        time.sleep(0.25)
        released = False

        def restore() -> None:
            nonlocal released
            if released:
                return
            released = True
            try:
                root.send_event(protocol.event.ClientMessage(window=win, client_type=atom("_NET_ACTIVE_WINDOW"),
                                                             data=(32, [2, X.CurrentTime, 0, 0, 0])), event_mask=mask)
                win.map()
                d.sync()
                d.close()
            except Exception:  # noqa: BLE001 - the terminal may be gone
                pass
        def in_front() -> bool:
            """Is the hidden terminal back in front (the model clicked it in the taskbar)?"""
            try:
                return bool(not released and int((prop(root, "_NET_ACTIVE_WINDOW") or [0])[0]) == win.id)
            except Exception:  # noqa: BLE001
                return False
        restore.in_front = in_front                 # type: ignore[attr-defined]
        return restore
    except Exception:  # noqa: BLE001 - never a reason not to run the task
        return lambda: None


def _sh(cmd: str) -> str:
    try:
        return subprocess.run(["sh", "-c", cmd], capture_output=True, text=True, timeout=10).stdout
    except subprocess.TimeoutExpired:
        return ""


def foreground() -> str | None:
    """The focused window's title, with xdotool on this X display."""
    if os.environ.get("DISPLAY") and shutil.which("xdotool"):
        for how in ("getactivewindow", "getwindowfocus"):
            r = subprocess.run(["xdotool", how, "getwindowname"], capture_output=True, text=True, timeout=2)
            if r.returncode == 0 and r.stdout.strip():
                return r.stdout.strip()
    return None


def focus(title: str) -> str | None:
    """xdotool on this X display; None with no display (LocalEnv then says it can't)."""
    if sys.platform.startswith("linux") and os.environ.get("DISPLAY"):
        return focus_module.x11(_sh, title)
    return None


def prepare() -> None:
    pass


hide_terminal = hide_x11_terminal
CLEAR_LINE = ["ctrl", "u"]


def primary(monitors: list[dict]) -> dict:
    return monitors[0]

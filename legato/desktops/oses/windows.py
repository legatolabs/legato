"""This computer's screen on Windows: the console window this program runs in, kept out of the agent's way."""
from __future__ import annotations

import sys
import threading
from typing import Callable

from legato.desktops import focus as focus_module

_console_users: dict[int, int] = {}


_console_lock = threading.Lock()


def hide_console() -> Callable[[], None]:
    """Windows: minimise the console window this program runs in, and give back a function that restores it. The
    agent sees and uses the whole screen, and a terminal left in front is the first thing it clicks and types into
    (first-time users' runs typed commands, and once Ctrl+C, into the terminal that launched them). No console
    window (a pipe, a terminal emulator's pseudo-console), or another OS: nothing to do."""
    if sys.platform != "win32":
        return lambda: None
    try:
        import ctypes
        user32, hwnd = ctypes.windll.user32, ctypes.windll.kernel32.GetConsoleWindow()
        with _console_lock:
            if hwnd not in _console_users:
                if not hwnd or not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
                    return lambda: None
                user32.ShowWindow(hwnd, 6)                # SW_MINIMIZE
            _console_users[hwnd] = _console_users.get(hwnd, 0) + 1
        released = False

        def restore() -> None:
            nonlocal released
            with _console_lock:
                if released:
                    return
                released = True
                _console_users[hwnd] -= 1
                if not _console_users[hwnd]:
                    del _console_users[hwnd]
                    user32.ShowWindow(hwnd, 9)            # SW_RESTORE for the last screen using this console

        return restore
    except Exception:  # noqa: BLE001 - never a reason not to run the task
        return lambda: None


def foreground() -> str | None:
    """The focused window's title."""
    import ctypes
    user32 = ctypes.windll.user32                    # type: ignore[attr-defined]
    hwnd = user32.GetForegroundWindow()
    buf = ctypes.create_unicode_buffer(512)
    user32.GetWindowTextW(hwnd, buf, 512)
    return buf.value or None


def prepare() -> None:
    pass


hide_terminal = hide_console
focus = focus_module.win32                   # user32
CLEAR_LINE = ["esc"]                         # Escape clears a typed line in PowerShell and cmd


def primary(monitors: list[dict]) -> dict:
    """MSS 9 has no primary flag. Windows' primary display starts at (0, 0)."""
    return next((m for m in monitors if (m.get("left"), m.get("top")) == (0, 0)), monitors[0])

"""macOS: whether this process may post input and capture the screen (`permissions`), and whether Escape is held
down (`escape_held`, the person's stop)."""
from __future__ import annotations

import os
import sys
from typing import Callable

# ------------------------------------------------------------ macOS permissions and the Escape key
_lib = None


def _mac():
    """ApplicationServices through ctypes: no pyobjc needed, so `legato doctor` works before the local extra is in."""
    global _lib
    if _lib is None:
        import ctypes
        import ctypes.util
        _lib = ctypes.cdll.LoadLibrary(ctypes.util.find_library("ApplicationServices"))
    return _lib


def _flag(name: str, *args: int) -> bool | None:
    """Call a C function that returns a bool. None when it cannot be called (not macOS, or an older system)."""
    if sys.platform != "darwin":
        return None
    try:
        import ctypes
        f = getattr(_mac(), name)
        f.restype = ctypes.c_bool
        f.argtypes = [ctypes.c_uint32] * len(args)
        return bool(f(*args))
    except Exception:  # noqa: BLE001
        return None


def escape_held() -> bool:
    """Is the Escape key down on the real keyboard right now? (macOS; False elsewhere.)"""
    return bool(_flag("CGEventSourceKeyState", 1, 53))       # kCGEventSourceStateHIDSystemState, kVK_Escape


TERMINALS = {"Apple_Terminal": "Terminal", "iTerm.app": "iTerm", "vscode": "Visual Studio Code", "ghostty": "Ghostty",
             "WarpTerminal": "Warp", "WezTerm": "WezTerm", "kitty": "kitty", "Alacritty": "Alacritty", "Hyper": "Hyper"}
PANE = "x-apple.systempreferences:com.apple.preference.security?Privacy_"


def host_app() -> str:
    """The app macOS asks about: the one that started this Python (the terminal, the editor or the MCP client)."""
    name = TERMINALS.get(os.environ.get("TERM_PROGRAM", ""))
    return name or "the app that started this program (your terminal, editor or MCP client)"


def permissions(flag: Callable[..., bool | None] = _flag) -> dict:
    """{"accessibility": {...}, "screen_recording": {...}} on macOS, {} elsewhere. Each has `ok` (True, False, or None
    when it could not be checked) and, when not ok, `fix`: the System Settings pane and the app to switch on.
    These are the system's own read-only checks: they show no dialog and add nothing to System Settings."""
    if sys.platform != "darwin":
        return {}
    app = host_app()
    post = [flag("AXIsProcessTrusted"), flag("CGPreflightPostEventAccess")]
    acc = True if True in post else False if False in post else None
    rec = flag("CGPreflightScreenCaptureAccess")
    out = {}
    for key, ok, pane, anchor, what in (
            ("accessibility", acc, "Accessibility", "Accessibility", "the agent's clicks and keys are ignored"),
            ("screen_recording", rec, "Screen & System Audio Recording (Screen Recording before macOS 15)", "ScreenCapture",
             "screenshots show only the wallpaper")):
        fix = None
        if ok is False:
            fix = (f"without it {what}. Run: open \"{PANE}{anchor}\" (System Settings → Privacy & Security → "
                   f"{pane}), switch on {app}, then quit and reopen it. If it is not listed, add it with +; a "
                   f"Python started some other way is {sys.executable}")
        elif ok is None:
            fix = f"could not check; if it fails, see System Settings → Privacy & Security → {pane}"
        out[key] = {"ok": ok, "fix": fix}
    return out


def permission_problems(perms: dict | None = None) -> list[str]:
    """One line per permission that is known to be missing."""
    perms = permissions() if perms is None else perms
    return [f"macOS {k.replace('_', ' ')} permission is off: {v['fix']}" for k, v in perms.items() if v["ok"] is False]

"""What differs between the operating systems under this computer's screen (LocalEnv): a module each for macOS,
Windows and Linux (X11), with the same names (prepare, hide_terminal, focus, foreground, primary, CLEAR_LINE), and
this_os() to pick the one for sys.platform."""
from __future__ import annotations

import sys
from types import ModuleType


def this_os() -> ModuleType:
    """The module for this computer's OS, read at the call (a test can set sys.platform first). Other systems with
    an X display (the BSDs) get Linux's."""
    from legato.desktops.oses import mac, windows, x11
    return mac if sys.platform == "darwin" else windows if sys.platform == "win32" else x11

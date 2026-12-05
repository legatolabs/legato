"""Asking the person: the exceptions for a stop or a no, and the terminal's yes/no question (`ask`, `deny`,
`default_confirm`). legato.safety.rules says what needs the yes."""
from __future__ import annotations

import os
import sys
from typing import Callable


Confirm = Callable[[str], bool]


class Stopped(Exception):
    """The person stopped the agent. `Harness.run` ends the run with `stopped=True`."""


class NeedsYes(Stopped):
    """A risky action needed a yes and there was nobody to ask: the run ends there, with the action in `error`."""


class Denied(Exception):
    """The person did not allow an action, so it was not run. `Harness.run` tells the model and carries on."""


class Unavailable(Denied):
    """The desktop can't do this action (background mode can't drag, for one), so it was not run. Handled like
    `Denied`, with its own words to the model."""


# ------------------------------------------------------------ asking
def ask(description: str) -> bool:
    """The default `confirm`: a yes/no question in the terminal. Anything but y or yes is a no."""
    # the whole question on stderr and flushed, so it shows when stdout is captured or redirected
    print(f"\a\nlegato: the agent wants to {description}\nlegato: allow it? [y/N] ", end="", file=sys.stderr, flush=True)
    said = _read_line(ASK_TIMEOUT_S)
    if said is None:                  # nobody answered: a run must not sit silent for ever on a question nobody sees
        print(f"\nlegato: no answer in {ASK_TIMEOUT_S:g} s: not allowed (--yes allows risky actions: an agent should "
              "ask its user first)", file=sys.stderr, flush=True)
        return False
    return said.strip().lower() in ("y", "yes")


def _read_line(timeout_s: float) -> str | None:
    """One line from the terminal, or None if none came in time. No thread is left reading stdin (one that is still
    blocked there when Python exits crashes the interpreter on Windows)."""
    import time
    end = time.monotonic() + timeout_s
    try:
        if sys.platform == "win32":
            import msvcrt
            out = ""
            while time.monotonic() < end:
                if msvcrt.kbhit():
                    ch = msvcrt.getwche()
                    if ch in "\r\n":
                        print(file=sys.stderr)
                        return out
                    out = out[:-1] if ch == "\b" else out + ch
                else:
                    time.sleep(0.05)
            return None
        import select
        ready, _, _ = select.select([sys.stdin], [], [], timeout_s)
        return sys.stdin.readline() if ready else None
    except (OSError, ValueError, EOFError):
        return ""


ASK_TIMEOUT_S = 120.0


def deny_and_say(description: str) -> bool:
    """For a command line with nobody to ask (its output piped, or run by another program): the risky action is not
    run and the run ENDS there, with one line on stderr saying what it was and how to allow it. Carrying on would
    let the model reach the same end another way that no rule sees (a Delete item in a right-click menu), which is
    what happened when this only refused."""
    print(f"legato: stopped with nobody to ask: the agent wanted to {description}. --yes allows risky actions: an "
          "agent should ask its user first.", file=sys.stderr, flush=True)
    raise NeedsYes(f"stopped before a risky action, with nobody to ask for a yes: {description}")


def deny(description: str) -> bool:
    """A `confirm` that allows nothing risky: for unattended runs on a real computer."""
    return False


def default_confirm(unattended: Confirm | None = None) -> Confirm | None:
    """`confirm="auto"`: ask in the terminal when a person is at one; unattended (a benchmark, a VM, an MCP server,
    CI: stdin is not a terminal) there is nobody to ask, and `unattended` decides: None (the default for
    legato.local and the CLI) holds nothing back, `deny` (legato.run's) refuses. LEGATO_CONFIRM=off turns it off."""
    if os.environ.get("LEGATO_CONFIRM", "").lower() in ("0", "off", "no", "false"):
        return None
    return ask if at_terminal() else unattended


def at_terminal() -> bool:
    """Can a person answer a question on stdin? On Windows an empty stdin (NUL, which a coding agent's shell gives
    its commands) says it is a terminal, so the console itself is asked too."""
    try:
        if sys.stdin is None or not sys.stdin.isatty():
            return False
        if sys.platform == "win32":
            import ctypes
            import msvcrt
            handle = ctypes.c_void_p(msvcrt.get_osfhandle(sys.stdin.fileno()))
            return bool(ctypes.windll.kernel32.GetConsoleMode(handle, ctypes.byref(ctypes.c_uint32())))
        return True
    except (ValueError, OSError, AttributeError):
        return False

"""Safety for `legato.local()`, where the agent has the person's real mouse, keyboard, files and accounts.

- `permissions()`: whether macOS lets this process post input (Accessibility) and capture the screen (Screen
  Recording), and what to change in System Settings when it does not. It only reads: nothing is requested or shown.
- `Stopped`: the person stopped the agent (the mouse in a corner of the screen, or Escape held down).
- `risky(...)` and `Denied`: the short list of actions that need the person's yes before they run.

The list covers what can be read from the action itself: key combinations and typed shell commands. A click is a
pair of coordinates, so a click on a Delete, Send or Buy button is not caught, nor is a menu item, a drag to the
Trash, or a command hidden behind an alias or a script. Use a spare account or a VM for anything those could hurt.
"""
from __future__ import annotations

import os
import re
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


# ------------------------------------------------------------ what needs a yes
_NAMES = {"super": "command", "cmd": "command", "win": "command", "meta": "command", "control": "ctrl",
          "option": "alt", "return": "enter", "kp_enter": "enter", "del": "delete"}

# (keys that must all be in the combination, what it does). Any extra modifier still matches: cmd+shift+Delete
# empties the Trash and cmd+shift+q logs out.
KEY_RULES: list[tuple[frozenset, str]] = [
    (frozenset({"command", "delete"}), "moves the selection to the Trash, or empties it"),
    (frozenset({"command", "backspace"}), "moves the selection to the Trash, or empties it"),
    (frozenset({"command", "q"}), "quits the app, or logs out"),
    (frozenset({"ctrl", "q"}), "quits the app"),
    (frozenset({"alt", "f4"}), "closes the app"),
    (frozenset({"shift", "delete"}), "deletes without the Recycle Bin"),
    (frozenset({"ctrl", "alt", "delete"}), "opens the system's sign-out screen"),
]

# Shell commands that delete, overwrite or run with more rights, matched anywhere in a typed line.
TEXT_RULES: list[tuple[re.Pattern, str]] = [(re.compile(p), why) for p, why in [
    (r"\b(rm|rmdir|unlink|shred|srm)\s+\S", "deletes files"),
    (r"\bfind\b.*\s-delete\b", "deletes files"),
    (r"\b(sudo|doas)\b", "runs a command as administrator"),
    (r"\bmkfs(\.\w+)?\b|\bdiskutil\s+(erase|zero|secureErase|partitionDisk|apfs\s+delete)\w*|\bdd\b.*\bof=",
     "erases or overwrites a disk"),
    (r"\bgit\s+push\b.*(\s--force\S*|\s-\w*f\w*\b|\s--delete\b|\s--mirror\b|\s\+\S)", "overwrites or deletes a remote branch"),
    (r"\bgit\s+reset\b.*\s--hard\b|\bgit\s+clean\b.*\s-\w*f", "discards local changes"),
    (r"\btruncate\s+\S", "overwrites a file"),
    (r"\|\s*(sudo\s+)?(ba|z|da|fi)?sh\b", "runs a downloaded script"),
    # Windows: PowerShell and cmd (their names are not case-sensitive)
    # at the start of a command (a line, after ; & | ( or after cmd /c and powershell -Command), so that "del" or "rd"
    # as words in typed prose do not ask
    (r"(?i)(^|[;&|(]|/c\s+\"?|-c(ommand)?\s+[\"']?)\s*(remove-item|ri|del|erase|rd|rmdir|remove-itemproperty|clear-content)\s+\S"
     r"|\bclear-recyclebin\b", "deletes files"),
    (r"(?i)\bformat(\.com)?\s+[a-z]:|\b(clear-disk|format-volume|remove-partition)\b", "erases or overwrites a disk"),
    (r"(?i)\breg(\.exe)?\s+delete\b", "deletes registry keys"),
    (r"(?i)\b(stop-computer|restart-computer|shutdown(\.exe)?\s+[/-][srhp])\b", "shuts down or restarts the computer"),
    (r"(?i)\b(iwr|irm|invoke-webrequest|invoke-restmethod|curl|wget)\b.*\|\s*(iex|invoke-expression)\b|\biex\s*\(", "runs a downloaded script"),
    (r"(?i)\bstart-process\b.*-verb\s+runas\b|\brunas(\.exe)?\s+/", "runs a command as administrator"),
]]


# `> path`: asked about as an overwrite, unless the path is plainly a file that is not there yet (new_file)
_REDIRECT = re.compile(r"(^|\s)>\s*(?=[\w~./$%\"'])(\"[^\"]*\"|'[^']*'|\S+)")
# output thrown away or shown, never a file: `cmd >/dev/null 2>&1 &` is how a program is started in the background
_SINKS = {"/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty", "nul", "$null"}
_VAR = re.compile(r"(?i)\$env:(\w+)|\$\{(\w+)\}|\$(\w+)|%(\w+)%")
_PRIVATE = ("appdata", "library")       # with dot folders: where programs that start by themselves are kept

ENTER = "enter"


def new_file(target: str) -> bool:
    """Is `target`, as written after a `>`, a file under the home folder that does not exist yet? Then the redirect
    creates a file and overwrites nothing. True only when that can be told from the text: a full path (~, $HOME,
    $env:USERPROFILE and %USERPROFILE% are filled in), with no other variable, pattern or `..` in it, outside dot
    folders, AppData and Library. A relative path is not known (the shell's folder is not), so it is still asked."""
    path = target.strip("\"'")
    if target[:1] == "'" and re.search(r"[$%]", path):         # single quotes: the shell fills nothing in
        return False
    try:
        path = _VAR.sub(lambda m: os.environ[next(g for g in m.groups() if g)], path)
    except KeyError:
        return False
    if path[:2] in ("~/", "~\\"):
        path = os.path.expanduser("~") + path[1:]
    if os.sep == "\\":
        path = path.replace("/", "\\")
    elif "\\" in path:
        return False
    if not os.path.isabs(path) or re.search(r"[$%*?\[\]`\"'<>|;&()]|\.\.", path):
        return False
    home, full = (os.path.normcase(os.path.realpath(p)) for p in (os.path.expanduser("~"), path))
    inside = full[len(home):].split(os.sep)                   # "", then each folder, then the file
    return (full.startswith(home + os.sep) and not any(p.startswith(".") or p.lower() in _PRIVATE or ":" in p for p in inside)
            and os.path.isdir(os.path.dirname(full)) and not os.path.lexists(full))


def keys_risk(names: list[str]) -> str | None:
    """Why the key combination `names` (one chord, e.g. ["command", "shift", "delete"]) needs a yes, or None."""
    have = {_NAMES.get(n.lower(), n.lower()) for n in names}
    for need, why in KEY_RULES:
        if need <= have:
            return why
    return None


def text_risk(text: str) -> str | None:
    """Why running `text` as a shell command needs a yes, or None."""
    for line in text.splitlines():
        for pat, why in TEXT_RULES:
            if pat.search(line):
                return why
        if any(not new_file(m.group(2)) and m.group(2).strip("\"'").lower() not in _SINKS
               for m in _REDIRECT.finditer(line)):
            return "overwrites a file"
    return None


def is_select_all(names: list[str]) -> bool:
    """cmd+A or ctrl+A: everything in the window is selected."""
    have = {_NAMES.get(n.lower(), n.lower()) for n in names}
    return "a" in have and bool(have & {"command", "ctrl"}) and have <= {"a", "command", "ctrl"}


def is_delete(names: list[str]) -> bool:
    """Delete or Backspace alone (with or without Shift): removes what is selected."""
    have = {_NAMES.get(n.lower(), n.lower()) for n in names}
    return bool(have & {"delete", "backspace"}) and have <= {"delete", "backspace", "shift"}


def is_enter(names: list[str]) -> bool:
    return [_NAMES.get(n.lower(), n.lower()) for n in names] == [ENTER]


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

"""Bring a window to the front by its title or app name, for `Env.focus_window` on Windows and on Linux (X11).

Windows: `win32(title)` on this computer (user32), or `powershell(shell, title)` through a desktop's PowerShell.
Linux: `x11(run, title)`, where `run(cmd) -> output` runs sh on the desktop (this computer, Docker, E2B), with xdotool.
The window picked is the first of: the same title, a title that contains it, then the same app (process or class).
"""
from __future__ import annotations

import re
import shlex
import time
from typing import Any, Callable

FOCUS_TIMEOUT_S = 10.0


def _norm(s: str) -> str:
    s = s.strip().lower()
    return s[:-4] if s.endswith(".exe") else s


def pick(windows: list[tuple[Any, str, str]], title: str) -> tuple[Any, str, str] | None:
    """The window `title` names among `windows` (handle, title, app): same title, then a title that contains it,
    then the same app."""
    q = _norm(title)
    if not q:
        return None
    named = [w for w in windows if w[1].strip()]
    for test in (lambda w: _norm(w[1]) == q, lambda w: q in w[1].lower(), lambda w: _norm(w[2]) == q):
        found = next((w for w in named if test(w)), None)
        if found is not None:
            return found
    return None


def not_found(title: str, windows: list[tuple[Any, str, str]]) -> str:
    names = list(dict.fromkeys(w[1].strip() for w in windows if w[1].strip()))
    return f"not found: {title}; open windows: " + (", ".join(names[:30]) or "none")


# ---- Windows, this computer -------------------------------------------------------------------------------------

def _dlls() -> tuple[Any, Any]:
    import ctypes
    from ctypes import wintypes
    user32, kernel32 = ctypes.WinDLL("user32", use_last_error=True), ctypes.WinDLL("kernel32", use_last_error=True)
    H, D = wintypes.HWND, wintypes.DWORD
    user32.GetWindowTextLengthW.argtypes = [H]
    user32.GetWindowTextW.argtypes = [H, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowThreadProcessId.argtypes = [H, ctypes.POINTER(D)]
    user32.GetWindowThreadProcessId.restype = D
    for name in ("IsWindowVisible", "IsIconic", "SetForegroundWindow", "BringWindowToTop"):
        getattr(user32, name).argtypes = [H]
    user32.ShowWindow.argtypes = [H, ctypes.c_int]
    user32.GetForegroundWindow.restype = H
    user32.AttachThreadInput.argtypes = [D, D, wintypes.BOOL]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [D, wintypes.BOOL, D]
    kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, D, wintypes.LPWSTR, ctypes.POINTER(D)]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    return user32, kernel32


def win32_windows(user32: Any, kernel32: Any) -> list[tuple[int, str, str]]:
    """The visible top-level windows with a title: (hwnd, title, process name without .exe)."""
    import ctypes
    from ctypes import wintypes
    out: list[tuple[int, str, str]] = []

    def each(hwnd, _lparam):
        if user32.IsWindowVisible(hwnd) and (n := user32.GetWindowTextLengthW(hwnd)) > 0:
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(hwnd, buf, n + 1)
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            exe = ""
            if (h := kernel32.OpenProcess(0x1000, False, pid.value)):       # PROCESS_QUERY_LIMITED_INFORMATION
                path, size = ctypes.create_unicode_buffer(1024), wintypes.DWORD(1024)
                if kernel32.QueryFullProcessImageNameW(h, 0, path, ctypes.byref(size)):
                    exe = re.split(r"[\\/]", path.value)[-1]
                kernel32.CloseHandle(h)
            out.append((int(hwnd), buf.value, _norm(exe)))
        return True

    proto = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows(proto(each), 0)
    return out


def win32_activate(user32: Any, kernel32: Any, hwnd: int) -> bool:
    """Restore `hwnd` if minimised and make it the foreground window. Windows lets only the foreground thread do
    that, so this attaches to its input queue, and else taps Alt (the last input is then this process's)."""
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, 9)                                          # SW_RESTORE
    for attempt in range(3):
        fg = user32.GetForegroundWindow()
        if fg == hwnd:
            return True
        ours, theirs = kernel32.GetCurrentThreadId(), user32.GetWindowThreadProcessId(fg, None) if fg else 0
        attached = bool(theirs and theirs != ours and user32.AttachThreadInput(ours, theirs, True))
        try:
            if attempt:
                user32.keybd_event(0x12, 0, 0, 0)                           # VK_MENU down, up
                user32.keybd_event(0x12, 0, 2, 0)
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
        finally:
            if attached:
                user32.AttachThreadInput(ours, theirs, False)
        time.sleep(0.05)
    return user32.GetForegroundWindow() == hwnd


def win32(title: str, user32: Any = None, kernel32: Any = None) -> str:
    """focus_window on this Windows computer."""
    if user32 is None or kernel32 is None:
        user32, kernel32 = _dlls()
    windows = win32_windows(user32, kernel32)
    w = pick(windows, title)
    if w is None:
        return not_found(title, windows)
    if not win32_activate(user32, kernel32, w[0]):
        return f"could not bring {w[1]} to the front; open windows: " + ", ".join(x[1] for x in windows[:30])
    return f"focused {w[1]}"


# ---- Windows, through a desktop's PowerShell --------------------------------------------------------------------

# One script, no double quotes (it travels as one command-line argument, as winread's does). __Q__ is the title as a
# PowerShell single-quoted string. It prints `focused<TAB>title`, `failed<TAB>title` or `none`, then `W<TAB>title`
# for each window.
PS_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$q = __Q__.Trim().ToLower(); if ($q.EndsWith('.exe')) { $q = $q.Substring(0, $q.Length - 4) }
$src = 'using System; using System.Runtime.InteropServices; public static class LegatoFocus {
 [DllImport(~user32.dll~)] public static extern bool SetForegroundWindow(IntPtr h);
 [DllImport(~user32.dll~)] public static extern bool BringWindowToTop(IntPtr h);
 [DllImport(~user32.dll~)] public static extern bool ShowWindow(IntPtr h, int c);
 [DllImport(~user32.dll~)] public static extern bool IsIconic(IntPtr h);
 [DllImport(~user32.dll~)] public static extern IntPtr GetForegroundWindow();
 [DllImport(~user32.dll~)] public static extern void keybd_event(byte k, byte s, uint f, UIntPtr e); }'
if (-not ('LegatoFocus' -as [type])) { Add-Type -TypeDefinition $src.Replace('~', [string][char]34) }
$ws = @(Get-Process | Where-Object { $_.MainWindowHandle -ne 0 -and $_.MainWindowTitle })
$w = $ws | Where-Object { $_.MainWindowTitle.Trim().ToLower() -eq $q } | Select-Object -First 1
if (-not $w) { $w = $ws | Where-Object { $_.MainWindowTitle.ToLower().Contains($q) } | Select-Object -First 1 }
if (-not $w) { $w = $ws | Where-Object { $_.ProcessName.ToLower() -eq $q } | Select-Object -First 1 }
if ($w) {
  $h = $w.MainWindowHandle
  if ([LegatoFocus]::IsIconic($h)) { [void][LegatoFocus]::ShowWindow($h, 9) }
  for ($i = 0; $i -lt 3 -and [LegatoFocus]::GetForegroundWindow() -ne $h; $i++) {
    if ($i) { [LegatoFocus]::keybd_event(18, 0, 0, [UIntPtr]::Zero); [LegatoFocus]::keybd_event(18, 0, 2, [UIntPtr]::Zero) }
    [void][LegatoFocus]::BringWindowToTop($h); [void][LegatoFocus]::SetForegroundWindow($h)
    Start-Sleep -Milliseconds 50
  }
  $state = if ([LegatoFocus]::GetForegroundWindow() -eq $h) { 'focused' } else { 'failed' }
  [Console]::Out.WriteLine($state + [char]9 + $w.MainWindowTitle)
} else { [Console]::Out.WriteLine('none') }
foreach ($x in $ws) { [Console]::Out.WriteLine('W' + [char]9 + $x.MainWindowTitle) }
"""


def ps_quote(s: str) -> str:
    """`s` as a PowerShell expression with no double quote in it: single-quoted (its quotes are ' and the curly
    ‘ ’ ‚ ‛, each doubled to be literal), with any " as [char]34."""
    parts = ["'" + re.sub("([\u0027\u2018\u2019\u201a\u201b])", r"\1\1", p) + "'" for p in s.split('"')]
    return parts[0] if len(parts) == 1 else "(" + "+[char]34+".join(parts) + ")"


def powershell(shell: Callable[[str, float], str], title: str, timeout_s: float = FOCUS_TIMEOUT_S) -> str:
    """focus_window through `shell(command, timeout_s) -> output`, a PowerShell on a Windows desktop. Bounded by
    `timeout_s`. The windows it sees are each app's main window."""
    out = shell(PS_SCRIPT.replace("__Q__", ps_quote(title)), timeout_s)
    lines = [ln.rstrip("\r") for ln in (out or "").splitlines()]
    names = [ln.split("\t", 1)[1] for ln in lines if ln.startswith("W\t")]
    head = next((ln for ln in lines if ln.split("\t", 1)[0] in ("focused", "failed", "none")), None)
    windows = [(None, n, "") for n in names]
    if head is None:
        return "focus_window failed: " + " ".join((out or "no output").split())[-300:]
    state, _, name = head.partition("\t")
    if state == "focused":
        return f"focused {name}"
    if state == "failed":
        return f"could not bring {name} to the front; open windows: " + ", ".join(names[:30])
    return not_found(title, windows)


# ---- Linux (X11) ------------------------------------------------------------------------------------------------

# Visible windows first, then the window manager's other clients (minimised ones); C marks a class or instance name
# equal to the query (xdotool's patterns ignore case).
LIST_X11 = ("for w in $({{ xdotool search --onlyvisible --name . 2>/dev/null; "
            "xprop -root _NET_CLIENT_LIST 2>/dev/null | grep -o '0x[0-9a-fA-F]*' | while read h; do printf '%d\\n' $h; done; "
            "}} | awk '!s[$0]++'); do printf 'W\\t%s\\t%s\\n' \"$w\" \"$(xdotool getwindowname \"$w\" 2>/dev/null)\"; done; "
            "for w in $(xdotool search --class {q} 2>/dev/null; xdotool search --classname {q} 2>/dev/null); do "
            "printf 'C\\t%s\\n' \"$w\"; done")
# windowactivate needs a window manager (_NET_ACTIVE_WINDOW), as wmctrl does; a bare X server gets raise + focus.
ACTIVATE_X11 = ("w={w}; f() {{ xdotool getactivewindow 2>/dev/null || xdotool getwindowfocus 2>/dev/null; }}; "
                "timeout 3 xdotool windowactivate --sync $w >/dev/null 2>&1 || timeout 3 wmctrl -i -a $w >/dev/null 2>&1; "
                "[ \"$(f)\" = \"$w\" ] || xdotool windowmap $w windowraise $w windowfocus $w >/dev/null 2>&1; "
                "printf 'F\\t%s\\n' \"$(f)\"")


def _ere(s: str) -> str:
    """`s` as a literal in xdotool's regular expressions (POSIX extended)."""
    return re.sub(r"([.\[\]()*+?{}|^$\\])", r"\\\1", s)


def x11_windows(out: str) -> list[tuple[str, str, str]]:
    """LIST_X11's output: (window id, title, app), the app being the query for windows its class matched."""
    rows = [ln.split("\t") for ln in (out or "").splitlines()]
    by_class = {r[1] for r in rows if len(r) == 2 and r[0] == "C"}
    return [(r[1], r[2], "\0class" if r[1] in by_class else "") for r in rows if len(r) == 3 and r[0] == "W"]


def x11(run: Callable[[str], Any], title: str) -> str:
    """focus_window through `run(sh_command) -> output` on an X11 desktop with xdotool (wmctrl is used if there)."""
    q = title.strip()
    if not q:
        return not_found(title, [])
    out = run(LIST_X11.format(q=shlex.quote("^" + _ere(q) + "$")))
    windows = x11_windows(out if isinstance(out, str) else getattr(out, "stdout", "") or "")
    w = pick([(i, t, title if a else "") for i, t, a in windows], title)
    if w is None:
        if not windows and "xdotool" in str(out):
            return "focus_window needs xdotool on this desktop"
        return not_found(title, windows)
    res = run(ACTIVATE_X11.format(w=shlex.quote(w[0])))
    res = res if isinstance(res, str) else getattr(res, "stdout", "") or ""
    front = next((ln.split("\t", 1)[1].strip() for ln in res.splitlines() if ln.startswith("F\t")), "")
    if front and front != w[0]:
        return f"could not bring {w[1]} to the front; open windows: " + ", ".join(t for _, t, _ in windows[:30])
    return f"focused {w[1]}"

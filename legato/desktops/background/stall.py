"""Which windows belong to which desktop, across Legato processes on this Mac: each desktop marks the windows it
works in (`_mark`), so another one leaves them alone (`_theirs`), and a window stuck on the screen is noted."""
from __future__ import annotations

import time


def _stall_file():
    from pathlib import Path
    return Path.home() / ".cache" / "legato" / "capture-stalled"


def _windows_dir():
    from pathlib import Path
    return Path.home() / ".cache" / "legato" / "windows"


def _alive(pid: int) -> bool:
    import os
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:                               # someone else's process: alive
        return True
    return True


_SWEPT: list = []


CLOSED_S = 120.0     # a window a desktop closed stays listed by macOS for a while: nobody takes it in that time


def _mark(name: str, what: str = "") -> None:
    """Note for other Legato processes that this one owns `name` ("<app pid>-<window id>") or is opening a window in
    an app ("making-<app pid>-<this pid>"). Two Legato processes in one Safari took each other's new windows."""
    import os
    try:
        d = _windows_dir()
        d.mkdir(parents=True, exist_ok=True)
        if not _SWEPT:                            # once a process: drop the notes of processes that have ended
            _SWEPT.append(True)
            for f in d.iterdir():
                try:
                    said = f.read_text()
                    if (time.time() - f.stat().st_mtime > CLOSED_S) if said == "closed" else not _alive(int(said or 0)):
                        f.unlink()
                except (OSError, ValueError):
                    pass
        (d / name).write_text(what or str(os.getpid()))
    except OSError:
        pass


def _unmark(name: str) -> None:
    try:
        (_windows_dir() / name).unlink()
    except OSError:
        pass


def _theirs(app_pid: int, wid: int, making: bool = True) -> bool:
    """Has another live Legato process taken window `wid`, or (making) is one opening a window in this app right now
    (its new window may be this one)?"""
    import os
    me, d = os.getpid(), _windows_dir()
    try:
        names = [f"{app_pid}-{wid}"] + ([p.name for p in d.glob(f"making-{app_pid}-*")] if making else [])
    except OSError:
        return False
    for name in names:
        try:
            f = d / name
            said = f.read_text()
            if said == "closed":                  # closed by its desktop, maybe still listed: nobody's to take
                if time.time() - f.stat().st_mtime < CLOSED_S:
                    return True
                continue
            owner = int(said or 0)
            if name.startswith("making-") and time.time() - f.stat().st_mtime > 15:
                continue                          # a marker left by a process that died while opening
        except (OSError, ValueError):
            continue
        if owner and owner != me and _alive(owner):
            return True
    return False


def _note_stall() -> None:
    """Remember that window capture stalled, so the next Legato process skips the API's 3 s wait for a while."""
    try:
        f = _stall_file()
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(str(time.time()))
    except OSError:
        pass


def _stall_left(window_s: float) -> float:
    """Seconds left of a recent stall's window (0 if none, or if it can't be read)."""
    try:
        return float(_stall_file().read_text()) + window_s - time.time()
    except (OSError, ValueError):
        return 0.0


def _within(seconds: float, fn):
    """fn() if it returns within `seconds`, else None (it finishes on its own in a background thread)."""
    import threading
    box: list = []
    t = threading.Thread(target=lambda: box.append(fn()), daemon=True)
    t.start()
    t.join(seconds)
    return box[0] if box else None

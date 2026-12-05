"""Bounce: batches that only switch windows, the screen cycling A, B, A, B, with nothing typed or run.

    b = Bounce()
    note = b.batch(actions, screens, seconds)   # after each planner batch; a note for its next call, or None

Both loops call it: legato.loop.point's planner-and-pointer loop and Harness's own loop (plan mode included). The
seconds of such batches add up in `switch_only_s`; batches with 3 or more undo keys count in `undo_bursts`.
"""
from __future__ import annotations

from collections import deque
from typing import Any, Iterable

from legato.desktops.settle import digest

SWITCH_NOTE = "you are switching windows without acting; use focus or act now"
WINDOW = 4                                   # batches looked at
CLICKS = ("click", "left_click", "double_click", "triple_click", "right_click", "middle_click")
NEUTRAL = ("wait", "screenshot", "mouse_move", "move")
_NAMES = {"control": "ctrl", "command": "super", "cmd": "super", "meta": "super", "win": "super",
          "windows": "super", "option": "alt", "escape": "esc", "grave": "`", "tab": "tab"}
SWITCH_KEYS = {frozenset(k.split("+")) for k in (
    "alt+tab", "alt+shift+tab", "ctrl+alt+tab", "super+tab", "super+shift+tab", "super+`", "alt+esc", "super")} | {
    frozenset(("super", str(n))) for n in range(10)}
UNDO_KEYS = {frozenset(("ctrl", "z")), frozenset(("super", "z"))}
TIME_KEYS = ("model_s", "act_s", "settle_s", "obs_s", "tool_s", "find_s")


def presses(keys: str) -> list[frozenset]:
    """Each press in a key string ("ctrl+z ctrl+z", "alt+Tab") as a set of normalised names."""
    return [frozenset(_NAMES.get(n, n) for n in p.lower().split("+") if n) for p in str(keys or "").split()]


def kind(a: Any) -> str:
    """"switch" (a click, or a key that changes windows), "neutral" (a wait) or "act" (anything else)."""
    if hasattr(a, "name") and hasattr(a, "args"):          # a ToolCall: a command ran
        return "act"
    t = getattr(a, "type", None) or getattr(a, "kind", None)
    if t is None or t in NEUTRAL:
        return "neutral"
    if t in CLICKS:
        return "switch"
    if t == "key":
        keys = presses(getattr(a, "keys", "") or "")
        return "switch" if keys and all(k in SWITCH_KEYS for k in keys) else "act"
    return "act"


def undos(actions: Iterable[Any]) -> int:
    """How many undo keys (ctrl+z, cmd+z) the actions press."""
    return sum(sum(k in UNDO_KEYS for k in presses(getattr(a, "keys", "") or ""))
               for a in actions if getattr(a, "type", None) == "key")


def batch_seconds(timing: dict) -> float:
    """A turn's seconds from its timing (the planner's share is in model_s already)."""
    return float(sum(timing.get(k) or 0.0 for k in TIME_KEYS))


def cycles(digests: list[str]) -> bool:
    """The screens come back to one seen before, after a different one (A, B, A)."""
    run = [d for i, d in enumerate(digests) if i == 0 or d != digests[i - 1]]
    return len(set(run)) >= 2 and len(run) > len(set(run))


class Bounce:
    def __init__(self, window: int = WINDOW):
        self.window = window
        self.recent: deque = deque(maxlen=window)    # [switch only, screens or their digests, seconds, counted]
        self.switch_only_s = 0.0
        self.undo_bursts = 0
        self.notes = 0

    def batch(self, actions: list, screens: list, seconds: float) -> str | None:
        """Record one batch (what ran, the settled screen after each, its seconds). SWITCH_NOTE when the last
        `window` batches only switched windows and the screens cycled; None otherwise."""
        if undos(actions) >= 3:
            self.undo_bursts += 1
        kinds = [kind(a) for a in actions]
        if not any(k != "neutral" for k in kinds):
            return None
        only = "act" not in kinds
        # the screens are hashed only when every batch in the window switched windows, the one time they are compared
        self.recent.append([only, list(screens) if only else [], seconds, False])
        if len(self.recent) < self.window or not all(b[0] for b in self.recent):
            return None
        for b in self.recent:
            b[1] = [s if isinstance(s, str) else digest(s) for s in b[1]]
        if not cycles([d for b in self.recent for d in b[1]]):
            return None
        for b in self.recent:
            if not b[3]:
                self.switch_only_s += b[2]
                b[3] = True
        self.notes += 1
        return SWITCH_NOTE

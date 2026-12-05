"""What a desktop backend for legato.rl.collect implements (Desktop), and the error collect() raises before it
starts (SetupError). legato.rl.collect exports both too."""
from __future__ import annotations

from typing import Any


class SetupError(RuntimeError):
    """collect() cannot start: the harness or desktop does not load here. Raised before any worker starts."""


class Desktop:
    """The interface of a desktop backend, and a base class with the optional parts filled in. Subclass it (or write
    any class with these methods) and pass it as `--backend path/to/file.py:Class` or
    `DesktopConfig(backend="module:Class", options={...})`; each worker process builds its own with `Class(**options)`.

    An action is what the harness produced: with `--harness legato` or `reference`, a `Code` (pyautogui code as a
    string, with the parsed `legato.Action` in `.action`); with `qwen`, QwenAgent's pyautogui code. "DONE" and "FAIL"
    end the episode: return done=True for them."""

    instruction: str = ""                 # the task as the policy is told it; set it in reset()
    reward_source: str = ""               # where evaluate()'s number comes from, written on every rollout

    def reset(self, task: dict) -> dict | None:
        """Put the environment in the task's start state and set self.instruction. `task` is the task's object from
        tasks.json, plus "_attempt". May return timing ({"total_s": ...})."""
        raise NotImplementedError

    def observe(self) -> dict:
        """{"screenshot": PNG bytes} of the screen now."""
        raise NotImplementedError

    def act(self, action: Any) -> tuple[dict, bool, dict | None]:
        """Run one action; return (the observation after it, done, timing or None)."""
        raise NotImplementedError

    def evaluate(self) -> float:
        """The reward of the attempt that just ended."""
        raise NotImplementedError

    def wait_after_reset(self) -> dict | None:
        return None

    def wait_before_eval(self) -> dict | None:
        return None

    def close(self) -> None:
        return None

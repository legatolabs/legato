"""A run's limits: its deadline, cancel event, cost and request caps, and where its screenshots are kept."""
from __future__ import annotations

import os
import threading
import time

from legato.model import PolicyError, RequestBudget
from legato.loop.result import RunResult


class _Limits:
    """A run's deadline (timeout_s), cancel event and cost limit, checked between model turns, and where its
    screenshots are kept (record_dir)."""

    def __init__(self, timeout_s: float | None = None, cancel: threading.Event | None = None,
                 max_cost_usd: float | None = None, record_dir: str | None = None, *, max_requests: int | None = None):
        self.budget = None if max_requests is None else RequestBudget(max_requests)
        self.timeout_s, self.cancel, self.max_cost_usd = timeout_s, cancel, max_cost_usd
        self.deadline = None if timeout_s is None else time.monotonic() + max(0.0, float(timeout_s))
        self.record_dir, self.shots = (str(record_dir) if record_dir else None), 0
        if self.record_dir:
            os.makedirs(self.record_dir, exist_ok=True)

    def remaining(self) -> float | None:
        return None if self.deadline is None else max(0.0, self.deadline - time.monotonic())

    def shot(self, png: bytes | None, name: str | None = None) -> str | None:
        """Save a screenshot under record_dir and return its path (None without record_dir)."""
        if not self.record_dir or not png:
            return None
        self.shots += 0 if name else 1
        path = os.path.join(self.record_dir, name or f"turn-{self.shots:03d}.png")
        with open(path, "wb") as f:
            f.write(png)
        return path

    def step(self, res: "RunResult", timing: dict, png: bytes | None = None) -> None:
        """What on_step and the trace get for a turn: the run's usage so far, and the screenshot's path."""
        timing["usage"] = dict(res.usage)
        path = self.shot(png)
        if path:
            timing["screenshot"] = path

    def hit(self, res: RunResult) -> bool:
        """True, with the result's status and error saying why, when the run has to end now."""
        if self.cancel is not None and self.cancel.is_set():
            res.status, res.error = "cancelled", "cancelled"
        elif self.deadline is not None and time.monotonic() >= self.deadline:
            res.status, res.error = "timeout", f"the run's time limit ({self.timeout_s:g} s) ran out"
        elif self.budget is not None and (self.budget.maximum == 0 or self.budget.refused):
            res.status = "max_requests"
            res.error = f"the run's model request limit ({self.budget.maximum}) was reached"
        elif self.max_cost_usd is not None and res.usage["cost_usd"] >= self.max_cost_usd:
            res.status = "max_cost"
            res.error = (f"the run's cost limit (${self.max_cost_usd:g}) was reached: "
                         f"${res.usage['cost_usd']:.4f} spent")
        else:
            return False
        return True


def _desktop_error(e: Exception) -> str:
    """A desktop's exception as RunResult.error."""
    if isinstance(e, PolicyError):
        return str(e)[:500]
    said = str(e) if isinstance(e, (RuntimeError, OSError)) and str(e) else f"{type(e).__name__}: {e}"
    return f"the desktop failed: {said}"[:300]

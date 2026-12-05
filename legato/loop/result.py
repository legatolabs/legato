"""How a run went: RunResult (what `Harness.run` returns), its status and the model calls' usage, and the
bookkeeping the loop and the pointing mode (legato/loop/point.py) share."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal, TypedDict

from legato.config import dot
from legato.desktops.env import Env


# How a run ended (RunResult.status); docs/python.md has the table of what to do about each:
#   done       the model called done                     failed     the model called fail (the task cannot be done)
#   max_steps  max_steps ran out first                   timeout    run(timeout_s=) ran out
#   cancelled  run(cancel=) was set                      stopped    the person stopped it (legato.safety.Stopped)
#   max_cost   run(max_cost_usd=) was passed             error      the model call or the desktop failed: `error`
#                                                                   says which and why
RunStatus = Literal["done", "failed", "max_steps", "timeout", "max_cost", "max_requests", "cancelled", "stopped", "error"]


class Usage(TypedDict):
    """A run's model calls that answered: tokens, and the cost the provider reports (OpenRouter does; others leave
    it 0). complete is False when a call was sent and cut off before its reply (a timeout, the run's deadline, a
    dropped connection) or sent twice (hedge_after_s): the provider may bill those, and they are not counted here."""
    prompt: int
    completion: int
    cached: int
    cost_usd: float
    complete: bool


def _no_stats() -> dict:
    return {"switch_only_s": 0.0, "shell_timeouts": 0, "per_app_s": {}, "undo_bursts": 0}


def _count_app(stats: dict, env: Env, seconds: float) -> None:
    """Add a turn's seconds to the app in front, when the desktop can tell (Env.foreground)."""
    try:
        app = env.foreground()
    except Exception:  # noqa: BLE001 - telemetry only
        app = None
    if app:
        per = stats.setdefault("per_app_s", {})
        per[app] = round(per.get(app, 0.0) + seconds, 2)


def _no_usage() -> Usage:
    return {"prompt": 0, "completion": 0, "cached": 0, "cost_usd": 0.0, "complete": True}


def _book(usage: Usage, rec: dict | None = None, error: Exception | None = None) -> None:
    """Add a model call's usage (rec), or note that a failed call (error) may have been billed."""
    if rec is not None:
        u = rec.get("usage") or {}
        for k in ("prompt", "completion", "cached"):
            usage[k] += u.get(k) or 0                     # type: ignore[literal-required]
        usage["cost_usd"] += u.get("cost") or 0.0
    if (rec is not None and (rec.get("cut") or rec.get("hedged"))) or getattr(error, "cut", 0):
        usage["complete"] = False


@dataclass
class RunResult:
    """How a run went. error: why, for every status but done (for failed, the model's reason, which is also in
    answer). status: how it ended (done, failed, max_steps, timeout, max_cost, max_requests, cancelled, stopped, error);
    done and failed: the model called done or fail (failed also when the desktop refused the same action 3 times, or
    6 in all); answer: the text the model ended with (a question's answer); error: why, when it ended any other way,
    or the refusals that ended it; steps: model calls (with a planner: the planner's and the other model's); actions:
    what ran, as text; wall_s: seconds; timings: per model call or turn; usage: tokens and cost of every model call
    (legato.Usage); trace: one dict per turn (what the model said, what ran, seconds, and the screenshot's path with
    run(record_dir=)); report(): one paragraph of all that."""
    task: str
    done: bool = False
    failed: bool = False
    steps: int = 0              # model turns
    actions: list = field(default_factory=list)
    timings: list = field(default_factory=list)
    wall_s: float = 0.0
    error: str | None = None
    stopped: bool = False       # the person stopped the run (legato.safety.Stopped): `error` says how
    answer: str = ""            # what the model said when it ended (the answer to "find out ..." tasks)
    usage: Usage = field(default_factory=_no_usage)
    planner: dict = field(default_factory=dict)   # with a planner: its calls, by trigger, seconds, tokens, cost, notes
    trace: list = field(default_factory=list)     # each turn, in order (with a planner: each planner call too)
    status: RunStatus = "error"  # how it ended (RunStatus above); every run sets it
    requirements: list = field(default_factory=list)  # with a planner or plan=True: the task's requirements at the end
    refused_done: int = 0       # done calls refused while a requirement was not verified
    # switch_only_s: seconds of batches that only switched windows (legato.loop.bounce); shell_timeouts; per_app_s:
    # seconds per app in front, where the desktop can tell; undo_bursts: batches with 3 or more undo keys
    stats: dict = field(default_factory=_no_stats)

    def report(self) -> str:
        tot = {k: sum(t.get(k, 0.0) for t in self.timings) for k in ("model_s", "act_s", "settle_s", "obs_s", "tool_s")}
        other = max(0.0, self.wall_s - sum(tot.values()))
        share = lambda v: f"{100 * v / self.wall_s:.0f}%" if self.wall_s else "-"  # noqa: E731
        cost = (self.usage or {}).get("cost_usd")
        counts = f"{self.steps} model turns, {len(self.actions)} actions" + (f", ${cost:.4f}" if cost else "")
        if self.failed and self.error and self.error != self.answer:     # ended by the harness: why
            head = f"failed: {self.error} (after {self.wall_s:.1f} s, {counts})"
        elif self.done or self.failed or not self.error or self.error.startswith("max_steps ("):
            status = "done" if self.done else "failed" if self.failed else (
                "out of steps" if self.status == "max_steps" else self.status)
            head = f"{status} in {self.wall_s:.1f} s, {counts}"
        else:                                            # the error first, then how long it took
            head = f"{self.error} (after {self.wall_s:.1f} s, {counts})"
        parts = [f"model {tot['model_s']:.1f} s ({share(tot['model_s'])})",
                 f"actions {tot['act_s']:.1f} s ({share(tot['act_s'])})",
                 f"waiting for the screen {tot['settle_s']:.1f} s ({share(tot['settle_s'])})",
                 f"screenshots {tot['obs_s']:.1f} s ({share(tot['obs_s'])})"]
        if tot["tool_s"]:
            parts.append(f"tools {tot['tool_s']:.1f} s ({share(tot['tool_s'])})")
        return f"{head}\n" + dot().join(parts + [f"other {other:.1f} s"]) + self._stats_line()

    def _stats_line(self) -> str:
        st = self.stats or {}
        bits = []
        if st.get("switch_only_s"):
            bits.append(f"{st['switch_only_s']:.1f} s switching windows without acting")
        for k, one in (("shell_timeouts", "shell timeout"), ("undo_bursts", "undo burst")):
            if st.get(k):
                bits.append(f"{st[k]} {one}{'s' if st[k] != 1 else ''}")
        apps = sorted((st.get("per_app_s") or {}).items(), key=lambda kv: -kv[1])[:5]
        if apps:
            bits.append("by app: " + ", ".join(f"{a[:40]} {v:.1f} s" for a, v in apps))
        return f"\n{'; '.join(bits)}." if bits else ""

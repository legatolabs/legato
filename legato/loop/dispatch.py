"""Running a turn's actions: a plan's steps in order until one cannot go on, the extra tools, and what the model
is told when the person says no or the desktop can't."""
from __future__ import annotations

import time
from typing import TYPE_CHECKING

from legato.actions import Action
from legato.desktops.env import Env
from legato.loop import plan as plans
from legato.loop.requirements import UNDO_NOTE, undos
from legato.safety import Denied, NeedsYes, Unavailable
from legato.tools import ToolCall, timed_out

if TYPE_CHECKING:
    from legato.loop.decide import Plan


REPEAT_TIMEOUT = "not run: this command already timed out twice in this run; use the screen or a different command"


DENIED_NOTE = ("The person at this computer did not allow this action, so it was NOT run, and neither were the "
               "actions after it in your last turn: {what}. Do not repeat it or pursue the declined outcome by another "
               "method. Continue with independent allowed steps, or call fail.")
UNAVAILABLE_NOTE = ("This desktop can't do that action, so it was NOT run, and neither were the actions after it in your "
                    "last turn: {what}. Do not repeat it. Do it another way, or call fail if there is none.")


def _refused(e: Denied) -> str:
    return (UNAVAILABLE_NOTE if isinstance(e, Unavailable) else DENIED_NOTE).format(what=e)


REFUSALS_TO_END = 3     # the same impossible action refused this often ends the run as failed, instead of a loop
REFUSALS_IN_ALL = 6     # and impossible actions of any kind, this often (Save's key, Save As's, then its buttons)


def _again(refusals: dict, e: Denied) -> str:
    """Count an impossible action; from its second refusal, or the fourth of any kind, tell the model plainly to
    stop (a background app's Save stays turned off however often, and however, it is asked for)."""
    if not isinstance(e, Unavailable):
        return ""
    n = refusals[str(e)] = refusals.pop(str(e), 0) + 1        # the latest refused stays last
    if n >= 2:
        return f" It has now been refused {n} times and can't be done here: call fail now and say what couldn't be done."
    total = sum(refusals.values())
    return (f" That is {total} actions refused in this run: if the task needs what they do, it can't be done here, so "
            "call fail now and say what couldn't be done." if total >= 4 else "")


def _refusals_end(refusals: dict) -> str:
    """Why the run ends now (the same impossible action, or too many of any kind), or ""."""
    if max(refusals.values(), default=0) >= REFUSALS_TO_END:
        return f"not possible here, refused {REFUSALS_TO_END} times: {max(refusals, key=refusals.get)}"
    if sum(refusals.values()) >= REFUSALS_IN_ALL:
        return f"not possible here: {REFUSALS_IN_ALL} actions were refused, the last: {list(refusals)[-1]}"
    return ""


class Dispatch:
    """Harness's tool dispatch: a plan's steps and the extra tools' calls."""

    def _run_plan(self, plan: Plan, env: Env, seen: bytes, timing: dict) -> tuple[list, list]:
        """Run a plan's steps in order until one cannot go on. Returns (screenshots, texts for the model). Sets
        plan.done only when done followed a check that passed and every step ran."""
        pngs, results, notes = [], [], []
        changed, check, last_xy, ran = False, None, None, 0
        stop = None

        def acted(obs) -> None:
            pngs.append(obs.screenshot)
            for k in ("act_s", "settle_s", "obs_s"):
                timing[k] += env.last.get(k, 0.0)
            if env.last.get("wait"):
                timing.setdefault("waits", []).append(env.last["wait"])

        def look() -> bytes:
            t = time.monotonic()
            png = env.observe().screenshot
            timing["obs_s"] += time.monotonic() - t
            return png

        def find(label: str, near):
            t = time.monotonic()
            try:
                png = look()
                return plans.find_text(png, label, near), png
            finally:
                timing["find_s"] = timing.get("find_s", 0.0) + time.monotonic() - t
        checked_screen = None
        n = len(plan.actions)
        reqs, warned, undone = plan.reqs, list(plan.warnings), 0
        for i, st in enumerate(plan.actions, 1):
            checked_screen = None
            try:
                if isinstance(st, ToolCall) and st.name == "focus":
                    out = env.focus_window(st.args["window"])
                    results.append(f"focus result:\n{out}")
                    if reqs is not None:
                        reqs.observe(out)
                    changed, check = True, None
                    if not out.startswith("focused"):
                        stop = f"step {i} (focus): {out[:300]}"
                        break
                elif isinstance(st, ToolCall):
                    t = time.monotonic()
                    out = self.call_tool(st)
                    timing["tool_s"] = timing.get("tool_s", 0.0) + time.monotonic() - t
                    results.append(f"{st.name} result:\n{out}")
                    if reqs is not None:
                        reqs.observe(out)
                    changed = True
                    check = not plans.tool_failed(out)
                    if check and self.strict_done and not plans.printed(out):
                        check = None                # it ran, but shows nothing that proves the task is done
                    if not check:
                        stop = f"step {i} ({'shell' if st.name == 'bash' else st.name}) failed"
                        break
                elif isinstance(st, plans.WaitFor):
                    t_end, found = time.monotonic() + st.timeout_s, None
                    while True:
                        found, frame = find(st.text, None)
                        if found or time.monotonic() >= t_end:
                            break
                        time.sleep(0.3)
                    checked_screen = frame
                    check = bool(found)
                    if found and self.strict_done:
                        check = None                # text on the screen, not proof: it may have been there before
                    if not found:
                        stop = f'step {i}: "{st.text}" did not appear within {st.timeout_s:g} s'
                        break
                elif isinstance(st, plans.FindClick):
                    xy, _ = find(st.text, st.near or last_xy)
                    if xy and st.fallback is not None:
                        timing["label_found"] = timing.get("label_found", 0) + 1
                    if not xy and st.fallback is not None:   # not there: the click the model aimed, if still safe
                        timing["label_missed"] = timing.get("label_missed", 0) + 1
                        xy = st.fallback
                        if changed and plans.target_moved(seen, look(), xy[0], xy[1]):
                            stop = f'step {i}: no "{st.text}" on the screen, and the screen changed where it would click'
                            break
                    if not xy:
                        stop = f'step {i}: no "{st.text}" on the screen'
                        break
                    acted(env.act(Action(st.kind, x=xy[0], y=xy[1])))
                    changed, check, last_xy = True, None, xy
                else:
                    if changed and st.type in plans.POINTER and st.x is not None and \
                            plans.target_moved(seen, look(), st.x, st.y):
                        stop = f"step {i}: the screen changed where it would {st.type.replace('_', ' ')}"
                        break
                    acted(env.act(st))
                    changed, check = True, None
                    if reqs is not None and st.type == "type" and st.text:
                        warned += reqs.near_misses(st.text)
                    if st.type == "key":
                        undone += undos(st.keys or "")
                    if st.x is not None:
                        last_xy = (st.x, st.y)
            except RuntimeError as e:          # no text reader here
                stop = f"step {i}: {e}"
                break
            ran = i
            timing["plan_ran"] = ran    # preserve completed steps when a later handoff interrupts the loop
        if stop:
            notes.append(f"The plan ran {ran} of {n} steps and stopped: {stop}. Nothing after it ran.")
        elif plan.invalid:                      # the model is told, or it sends the same step again
            notes.append(f"Step {n + 1} of your plan was not run, nor the steps after it: {plan.invalid}.")
        if plan.done and (stop or (n and check is not True)):
            if not stop:
                notes.append(("done was not taken: it counts only right after a shell or applescript step that exits "
                              "0 and prints what it checked." if self.strict_done else
                              "done was not taken: it counts only right after a check that passed (wait_for, or a "
                              "shell command that exits 0)." if any(self._plan_can()) else
                              "done was not taken: it counts only in a plan of its own, once you have seen the "
                              "screen your steps left.") + " Look at the screen, then call done if it is finished.")
            plan.done = False
        if plan.done and reqs:
            refusal = reqs.gate()
            if refusal:
                notes.append(refusal)
                plan.done = False
        if undone >= 3:
            warned.append(UNDO_NOTE.format(n=undone))
        notes += [f"Warning: {w}" for w in warned]
        if plan.failed and stop:                # fail was never reached: the model sees why the plan stopped first
            plan.failed = False
        timing["plan_steps"], timing["plan_ran"] = n, ran
        if stop:
            timing["plan_stop"] = stop[:120]
        elif plan.handoff and self.on_auth_handoff is not None:
            timing["auth_handoff"] = True
            if self.on_auth_handoff() is not True:
                raise NeedsYes("Authentication needs a person at the computer.")
            return [look()], results + ["The person returned control. Check the current screen before continuing."]
        last = plan.actions[ran - 1] if ran else None
        if checked_screen is not None:
            pngs.append(checked_screen)          # the screenshot on which the final wait succeeded or timed out
        elif stop or (changed and not isinstance(last, (Action, plans.FindClick))):
            pngs.append(look())
        return pngs, results + notes

    # ------------------------------------------------------------ the loop
    def call_tool(self, call: ToolCall) -> str:
        """Run one tool call. A handler that raises is reported to the model, not raised. A command that timed out
        twice in this run is not run again."""
        cmd = call.args.get("command", call.args.get("script")) if isinstance(call.args, dict) else None
        key = (call.name, cmd) if isinstance(cmd, str) else None
        if key is not None and self._timeouts.get(key, 0) >= 2:
            return REPEAT_TIMEOUT
        try:
            out = str(self.tools[call.name].handler(call.args))
        except Exception as e:  # noqa: BLE001 - the model sees the error and can try something else
            return f"error: {type(e).__name__}: {str(e)[:500]}"
        if key is not None and (timed_out(out) or out.startswith("compiled, then failed when it ran (timed out")):
            self._timeouts[key] = self._timeouts.get(key, 0) + 1
            if self._stats is not None:
                self._stats["shell_timeouts"] = self._stats.get("shell_timeouts", 0) + 1
        return out

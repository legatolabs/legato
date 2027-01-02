"""The model call: one turn's messages and tools sent, and the reply read into the actions to run (a `Plan`)."""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field

from legato.actions import Action, parse
from legato.claude_code import ClaudeCodeClient
from legato.loop import plan as plans
from legato.loop.requirements import Requirements
from legato.model import PolicyClient, PolicyError
from legato.tools import ToolCall
from legato.loop.history import Episode
from legato.loop.replies import CLAUDE_STYLE_ACTIONS, _named_calls, _progress, _said, computer_tool, no_tool_calls


@dataclass
class Plan:
    """One model turn: what to run, in order. Each action is an `Action`, a `ToolCall` (a tool given in `tools=`), or
    None for "take a screenshot" (the reference's screenshot action)."""
    rec: dict
    messages: list
    actions: list
    reply: list
    done: bool = False
    failed: bool = False
    cut_off: bool = False       # the reply hit the token limit before any action (a thinking model ran out of room)
    invalid: str = ""           # plan mode: why a step could not be read; it and the steps after it did not run
    handoff: bool = False       # yield to the person after the preceding steps finish
    warnings: list = field(default_factory=list)  # plan mode: requirements not taken, shown with this plan's results
    reqs: Requirements | None = None              # plan mode: the run's requirements (Episode.requirements)


class Decide:
    """Harness's model call: decide() sends a turn and reads its reply into a Plan."""

    def _plan_can(self) -> tuple[str, bool, bool]:
        """What a plan's steps can use here: (what the shell runs, "" for no shell; applescript; labels read off the
        screen for click_text, wait_for and labelled clicks)."""
        if self._labels is None:
            self._labels = plans.can_read()
        shell = self.tools.get("bash")
        return (shell.runs or "bash") if shell else "", "applescript" in self.tools, self._labels

    def _parse(self, args: dict, ep: Episode) -> tuple[Action | None, str]:
        if self.coords == "norm1000":
            return parse(args, ep.w, ep.h)
        a = dict(args)            # pixels of the image the model saw: onto the 0-1000 grid, then onto the screen
        for key in ("coordinate", "end_coordinate"):
            v = a.get(key)
            if isinstance(v, (list, tuple)) and len(v) >= 2:
                try:
                    a[key] = [float(v[0]) * 1000.0 / ep.mw, float(v[1]) * 1000.0 / ep.mh]
                except (TypeError, ValueError):
                    pass
        return parse(a, ep.w, ep.h, scale=1000.0)

    def decide(self, ep: Episode) -> Plan:
        """One model call: the actions to run next. Raises PolicyError when the call fails."""
        pinned = ep.requirements.pinned() if self.plan_mode else ""
        if isinstance(self.client, ClaudeCodeClient):
            # beside the task, a new status would change the first turn, and Claude Code would have to start again:
            # the list goes in the turn where it changed
            if pinned != ep.pinned:
                ep.turns[-1]["pinned"] = ep.pinned = pinned
            pinned = ""
        msgs = self._messages(ep.task, ep.mw, ep.mh, ep.turns, pinned=pinned)
        names = CLAUDE_STYLE_ACTIONS + (["screenshot"] if self.screenshot_action else [])
        if self.plan_mode:
            extra = {n: t.parameters for n, t in self.tools.items() if n not in ("bash", "applescript")}
            actions = plans.step_actions(*self._plan_can())
            if self.on_auth_handoff is not None:
                actions.append("auth_handoff")
            tools = ([plans.plan_tool(self.plan_max, progress=self.progress_note, actions=actions,
                                      extra=extra)]
                     if self.native_tools else None)
        else:
            tools = [computer_tool(names)] + [t.spec() for t in self.tools.values()] if self.native_tools else None
        # Claude caches only where asked: OpenRouter's automatic caching (one top-level marker that follows the end of
        # the conversation) stands in for the reference implementation's per-turn breakpoints
        try:
            rec = self._chat(msgs, max_tokens=self.max_tokens, temperature=self.temperature, tools=tools,
                             tool_choice="auto" if tools else None,
                             extra={"cache_control": {"type": "ephemeral"}} if self.cache else None)
        except PolicyError as e:
            if not tools or not no_tool_calls(str(e)):
                raise
            # this model or server takes no tool calls: ask for the actions as JSON in the reply, from here on
            self.native_tools = False
            return self.decide(ep)
        if self.plan_mode:
            return self._decide_plan(rec, msgs, ep)
        calls = _named_calls(rec, tuple(self.tools))
        plan = Plan(rec, msgs, [], [])
        text = (rec.get("content") or "").strip()
        said = text if rec.get("tool_calls") else _said(text)
        if said and (calls or rec.get("tool_calls")):
            plan.reply.append(said[:2000])
        for name, args in calls[: self.max_batch] if self.max_batch else calls:
            if name in self.tools:
                plan.actions.append(ToolCall(name, args))
                plan.reply.append(json.dumps({"tool": name, **args}, ensure_ascii=False))
                continue
            if self.tools and name != "computer":     # without tools, any name is read as `computer`, as before
                plan.reply.append(f"(unknown tool: {name})")
                break
            if self.screenshot_action and str(args.get("action", "")).lower() == "screenshot":
                plan.actions.append(None)
                plan.reply.append(json.dumps({"action": "screenshot"}))
                continue
            a, why = self._parse(args, ep)
            if a is None:
                plan.reply.append(f"(invalid action: {why})")
                break
            plan.reply.append(json.dumps({k: v for k, v in args.items() if v is not None}))
            if a.done:
                plan.done, plan.failed = a.type == "done", a.type == "fail"
                break
            plan.actions.append(a)
        if not calls:
            plan.cut_off = rec.get("finish_reason") == "length"
            plan.reply.append(text or ("(reply cut off at the token limit)" if plan.cut_off else "(no action)"))
            if self.end_on_text:   # the reference loop ends when the model answers without a tool call (any stop reason)
                plan.done = True
        return plan

    def _chat(self, *a, **kw) -> dict:
        """client.chat, sent again if it has not answered within hedge_after_s; the first reply wins."""
        if (not self.hedge_after_s or
                (isinstance(self.client, PolicyClient) and self.client.request_budget.get() is not None)):
            return self.client.chat(*a, **kw)
        import concurrent.futures as cf
        t0 = time.monotonic()
        pool = cf.ThreadPoolExecutor(max_workers=2)
        try:
            first = pool.submit(self.client.chat, *a, **kw)
            try:
                return first.result(timeout=self.hedge_after_s)
            except cf.TimeoutError:
                pass
            second = pool.submit(self.client.chat, *a, **kw)
            done, _ = cf.wait([first, second], return_when=cf.FIRST_COMPLETED)
            win = next(iter(done))
            try:
                rec = win.result()
            except Exception:  # noqa: BLE001 - the other one may still answer
                rec = (second if win is first else first).result()
            rec = dict(rec)
            rec["s"], rec["hedged"] = time.monotonic() - t0, True
            return rec
        finally:
            pool.shutdown(wait=False)

    def _decide_plan(self, rec: dict, msgs: list, ep: Episode) -> Plan:
        """A plan reply: its steps, in order, as Action / ToolCall / plans.FindClick / plans.WaitFor; done or fail last
        (asked for: run() decides whether it counts)."""
        plan = Plan(rec, msgs, [], [], reqs=ep.requirements)
        text = (rec.get("content") or "").strip()
        steps = plans.plan_steps(rec) or []
        said = text if rec.get("tool_calls") else _said(text)
        if said and (steps or rec.get("tool_calls")):
            plan.reply.append(said[:2000])
        items = plans.plan_requirements(rec)
        if items is not None:
            plan.warnings = ep.requirements.merge(items)
        if self.progress_note:
            note = _progress(rec)
            if note:
                plan.reply.append(f"Progress: {note[:300]}")
        shell = next((t for t in self.tools.values() if t.name == "bash"), None)
        labels = self._plan_can()[2]
        no_reader = ("this computer has no text reader, so {kind} can't run: click by coordinate, and look at the "
                     "screen in your next turn instead of waiting for a label")
        for st in steps[: self.plan_max]:
            kind = str(st.get("action", "")).lower().strip()
            if kind == "auth_handoff":
                plan.reply.append(kind)
                if self.on_auth_handoff is None:
                    plan.invalid = "this run has no authentication handoff"
                else:
                    plan.handoff = True
                break
            plan.reply.append(json.dumps({k: v for k, v in st.items() if v is not None}, ensure_ascii=False))
            if kind in ("done", "fail"):
                plan.done, plan.failed = kind == "done", kind == "fail"
                break
            label = st.get("text")
            if labels and kind in plans.LABELLED and isinstance(label, str) and label.strip() and \
                    label.strip().lower() not in plans.MODIFIERS:
                a, why = self._parse(st, ep)       # a labelled click: found by its label when it runs
                if a is None:
                    plan.invalid = why
                    break
                plan.actions.append(plans.FindClick(label.strip(), a.type, (a.x, a.y), fallback=(a.x, a.y)))
                continue
            if kind in self.tools and kind not in ("bash", "applescript"):     # another tool, as a step of its name
                props = self.tools[kind].parameters.get("properties") or {}
                plan.actions.append(ToolCall(kind, {k: st[k] for k in props if st.get(k) is not None}))
                continue
            if kind == "applescript":
                tool = self.tools.get("applescript")
                if tool is None or not isinstance(st.get("script"), str):
                    plan.invalid = ("applescript needs a script" if tool is not None else
                                    "there is no applescript step on this computer: use the screen")
                    break
                plan.actions.append(ToolCall("applescript", {k: st[k] for k in ("script", "check") if st.get(k)}))
                continue
            if kind == "type_value":
                ref = str(st.get("ref") or st.get("text") or "")
                v = ep.requirements.value(ref)
                if v is None:
                    plan.invalid = f'there is no stored value "{ref}"'
                    break
                plan.actions.append(Action("type", text=v))
                continue
            if kind == "focus":
                title = str(st.get("text") or st.get("window") or "").strip()
                if not title:
                    plan.invalid = "focus needs text: the window title or app name"
                    break
                plan.actions.append(ToolCall("focus", {"window": title}))
                continue
            if kind == "shell":
                if shell is None or not isinstance(st.get("command"), str):
                    plan.invalid = ("shell needs a command" if shell is not None else
                                    "there is no shell step in this run: use the screen (keys, typing, clicks)")
                    break
                t = st.get("timeout_s")
                plan.actions.append(ToolCall("bash", {"command": st["command"], **(
                    {"timeout_s": float(t)} if isinstance(t, (int, float)) and not isinstance(t, bool) else {})}))
            elif kind in ("click_text", "wait_for"):
                label = str(st.get("text") or "").strip()
                if not label or not labels:
                    plan.invalid = no_reader.format(kind=kind) if label else f"{kind} needs text"
                    break
                if kind == "wait_for":
                    t = min(plans.MAX_WAIT_S, max(0.5, float(st.get("timeout_s") or 5.0)))
                    plan.actions.append(plans.WaitFor(label, t))
                else:
                    near = None
                    if st.get("coordinate") is not None:
                        a, _ = self._parse({"action": "left_click", "coordinate": st["coordinate"]}, ep)
                        near = (a.x, a.y) if a else None
                    k = "double_click" if st.get("double") else "right_click" if st.get("right") else "click"
                    plan.actions.append(plans.FindClick(label, k, near))
            else:
                a, why = self._parse(st, ep)
                if a is None:
                    plan.invalid = why
                    break
                if a.done:
                    plan.done, plan.failed = a.type == "done", a.type == "fail"
                    break
                plan.actions.append(a)
        if plan.invalid:
            plan.reply.append(f"(invalid step: {plan.invalid})")
        if not steps:
            plan.cut_off = rec.get("finish_reason") == "length"
            plan.reply.append(text or ("(reply cut off at the token limit)" if plan.cut_off else "(no action)"))
        return plan

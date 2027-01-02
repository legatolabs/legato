"""An open computer-use harness for open models: bring any OpenAI-compatible endpoint (OpenRouter, Together, Fireworks,
your own vLLM or SGLang) and any desktop sandbox, and get a Claude-style `computer` tool loop that wastes less time.

    import legato
    agent = legato.Harness(model="qwen/qwen3-vl-235b-a22b-instruct", base_url="https://openrouter.ai/api/v1",
                           api_key=os.environ["OPENROUTER_API_KEY"])
    result = agent.run("Add a Total row under the table and save", legato.attach(e2b_sandbox))
    print(result.report())

What it does differently from a reference loop (each measured, see docs/benchmarks.md):
- Waits until the screen is ready after each action instead of sleeping a fixed 2-3 s (the sandbox adapter's ready
  signal; on E2B it runs inside the sandbox).
- Keeps the prompt cache-friendly: screenshots are dropped from the history in chunks, not one per step, so the
  model server's prefix cache keeps hitting (in our OSWorld study, dropping one per step cut the hit rate from 85% to 25%; docs/benchmarks.md).
- Lets the model batch a few actions it is sure of (click a field, type, press Enter) into one turn, and sends one
  screenshot after the batch instead of one per action.
- Asks for short replies: output tokens are the slowest part of a hosted model call.
- Bounds every model call (timeout and retry), so one stuck request cannot stall a run.
- Times every phase, so `result.report()` shows where the run's time went.

`Harness.reference(...)` is the comparison point: the loop of Anthropic's computer-use reference implementation
(anthropics/claude-quickstarts, computer-use-demo). It runs every tool call the model returns, sleeps 2 s before
each screenshot, sends a screenshot after every action, keeps every screenshot in the history and lets the model
write freely. Pair it with a sandbox that sleeps 2 s per action to reproduce that loop's timing.

Harness is the loop (run, _loop) over three parts, each in its own module: history.py builds what the model is
sent, decide.py makes the model call and reads its reply into a Plan (replies.py reads the calls), dispatch.py runs a
plan's steps and the extra tools. limits.py holds a run's deadline, cancel and caps.
"""
from __future__ import annotations

import os
import threading
import time
from typing import TYPE_CHECKING, Callable

from legato import config
from legato.actions import Action
from legato.claude_code import make_client, using
from legato.desktops.env import Env, awake_for_run
from legato.loop import plan as plans
from legato.loop.bounce import Bounce, batch_seconds
from legato.loop.decide import Decide, Plan  # noqa: F401 - Plan: also imported from here
from legato.loop.dispatch import (DENIED_NOTE, REPEAT_TIMEOUT, UNAVAILABLE_NOTE, Dispatch, _again,  # noqa: F401
                                  _refusals_end, _refused)
from legato.loop.history import REFERENCE_SYSTEM, Episode, History, is_claude
from legato.loop.limits import _desktop_error, _Limits
from legato.loop.point import run_pointed
from legato.loop.prompt import COORDS
from legato.loop.replies import (ANSWER_NOTE, _answer, _calls, _named_calls, _text_calls,  # noqa: F401
                                 asks_for_information, computer_tool, no_tool_calls)
from legato.loop.result import RunResult, RunStatus, Usage, _book, _count_app  # noqa: F401
from legato.model import PolicyClient, PolicyConfig, PolicyError
from legato.safety import Denied, NeedsYes, Stopped, Unavailable
from legato.tools import Tool, ToolCall

if TYPE_CHECKING:
    from legato.loop.delegate import Planner


END_NOTE = ("Your last reply had no action, so nothing happened. If the task is complete, call done; otherwise take "
            "the next step.")
ANSWER_ASK = ("You called done without the answer. This is the screen now: if the task asks for information, call done "
              "again with the answer itself in its text (the number, name or sentence asked for); if the page is not "
              "there yet, take the next step. If the task asks for no information, call done again.")


class Harness(History, Decide, Dispatch):
    """A computer-use agent loop for any OpenAI-compatible model."""

    def __init__(self, model: str | None = None, base_url: str | None = None, api_key: str | None = None, *,
                 coords: str | None = None,
                 image_max: int | None = 8, fold: int = 4, max_batch: int | None = 3, step_timeout_s: float = 60.0,
                 retries: int = 1, temperature: float = 0.0, max_tokens: int = 4096, native_tools: bool = True,
                 system: str | None = None, screenshot_each_action: bool = False, end_on_text: bool = False,
                 screenshot_action: bool = False, model_size: str | tuple | None = "auto",
                 cache_breakpoints: bool | None = None, extra_body: dict | None = None, profile: str = "legato",
                 tools: list[Tool] | None = None, plan: bool = False, plan_max_steps: int = 12,
                 end_fix: bool = False, hedge_after_s: float | None = None, ocr_cache: bool = False,
                 strict_done: bool = False, image_format: str = "jpeg", jpeg_quality: int = 85,
                 progress_note: bool = False,
                 history_scale: float | None = None, planner: "Planner | None" = None, ask_answer: bool | None = None,
                 on_auth_handoff: Callable[[], bool] | None = None):
        """plan: one `plan` tool whose steps (screen actions, click_text, shell through the `bash` tool in `tools`,
        wait_for, done) run in order until one cannot go on (legato/loop/plan.py). end_fix: a reply with no action gets
        a note to call done if the task is complete, and a second such reply in a row ends the task as done. coords: "norm1000" or "pixels" (default: pixels for Claude, norm1000 otherwise). image_max: screenshots kept
        in the prompt (None keeps all). max_batch: tool calls run per turn (None runs all). model_size: the size
        screenshots are sent at ("auto": Anthropic's recommended size for Claude, the screen size otherwise; None:
        the screen size; or (w, h)). cache_breakpoints: ask for prompt caching with a top-level cache_control (default: on for
        Claude; OpenRouter and Anthropic-compatible APIs read it). tools: more tools beside `computer`, such as
        `legato.tools.bash(env)`; each result goes back to the model as text. image_format: "jpeg" (default,
        jpeg_quality) or "png": screenshots go to the model as JPEG, the same pixels in about a fifth of the bytes; the
        upload is most of a hosted call's wait for its first token (a call 1.57 s against
        3.11 s at median through OpenRouter, the next action unchanged; on 27 Mac tasks a call 2.28 against
        3.80 s and a median task 18.5 against 23.7 s with passes held). "png" sends the screenshots lossless.
        ask_answer: a done with no text gets one more turn, with the screen its actions left and a note asking for the
        answer in done's text (GPT-6.1 Terra ended 20 of 20 Safari questions with an empty
        done, a plan's done often before the page loaded). None (the default): for a task whose words ask for
        information ("what", "tell me", "how many", a question mark: legato.loop.harness.asks_for_information), which is
        then also sent with a line asking for the answer in done's text; True: for every task; False: never. With a
        planner, the planner gives the answer and is asked once more the same way.
        plan: on a computer with no text reader (not macOS, no rapidocr-onnxruntime) the prompt leaves out click_text,
        wait_for and labelled clicks, and without a `bash` tool in `tools` it leaves out shell steps: plans are then
        screen actions, and done comes in a turn of its own.
        on_auth_handoff: in plan mode, a synchronous callback for a login or verification challenge the model
        recognizes. Earlier steps run first. Return True to resume from the current screen or False to stop.
        The host controls how long it waits for the person.
        With Claude Code (legato.config.CLAUDE_CODE_URL) native_tools and hedge_after_s are always off."""
        if on_auth_handoff is not None and (not plan or planner is not None):
            raise ValueError("on_auth_handoff requires plan=True without a separate planner")
        self.on_auth_handoff = on_auth_handoff
        key_source = "" if api_key is None else "the api_key passed to legato.Harness"
        if model is None or base_url is None or api_key is None:     # what `legato setup` saved
            cfg = config.load()
            if model is None and base_url is None:
                model, base_url = cfg.model or None, cfg.base_url or None
            elif base_url is None:
                base_url = cfg.base_url or None
            if not model or not base_url:
                raise ValueError(cfg.missing() or "pass model= and base_url=, or run legato setup")
            if api_key and config.is_claude_code(base_url):
                raise ValueError(config.CLAUDE_CODE_NO_KEY)
            if api_key is None:                     # the saved key goes only to the saved server
                same = base_url.rstrip("/") == cfg.base_url.rstrip("/")
                api_key, key_source = (cfg.key, cfg.key_source) if same else ("", "")
        if image_format not in ("png", "jpeg"):
            raise ValueError("image_format must be 'png' or 'jpeg'")
        claude_code = config.is_claude_code(base_url)
        self.claude = claude_code or is_claude(model)      # Claude Code also takes short names, such as "opus"
        if claude_code:                             # it takes no tool calls, and one call at a time
            native_tools, hedge_after_s = False, None
        coords = coords or ("pixels" if self.claude else "norm1000")
        if coords not in COORDS:
            raise ValueError(f"coords must be one of {list(COORDS)}")
        self.model, self.profile = model, profile
        self.client = make_client(PolicyConfig(base_url=base_url, model=model, api_key=api_key, version=profile,
                                               timeout_s=step_timeout_s, retries=retries, logprobs=False,
                                               token_ids=False, extra_body=dict(extra_body or {})))
        self.client.key_source = key_source        # named if the server refuses the key
        self.coords, self.image_max, self.fold = coords, image_max, max(1, fold)
        self.plan_mode, self.plan_max = plan, max(1, plan_max_steps)
        self.end_fix, self.ask_answer = end_fix, ask_answer
        self._labels: bool | None = None              # plan mode: whether the screen's text can be read here
        self.image_format, self.jpeg_quality = image_format, jpeg_quality
        self._jpeg: dict[str, str] = {}               # PNG b64 -> JPEG b64: each kept screenshot is encoded once
        # progress_note: each plan carries `progress`, one line of what is done and what is left; it stays in the
        # history as the model's own memory when older screenshots go
        self.progress_note = progress_note
        # history_scale: kept screenshots other than the newest go at this fraction of their size (e.g. 0.5, a
        # quarter of the image tokens); clicks are on the newest, so they are unaffected
        self.history_scale = history_scale
        self._scaled: dict[tuple, str] = {}
        # planner: a stronger model names the actions and this harness's model points (legato/loop/point.py)
        self.planner = planner
        self._timeouts: dict = {}                # (tool, command) -> times it timed out this run
        self._stats: dict | None = None          # the running result's stats
        self.on_usage = None                  # called with each pointer call's usage (legato/loop/point.py), for a cost meter
        # hedge_after_s: a call with no reply after this many seconds is sent again, and the first reply wins (the
        # provider stalls now and then: 25 calls of 12-66 s with short replies in our tests)
        self.hedge_after_s = hedge_after_s
        if ocr_cache:                         # a still screen is read once (the VM's reader takes ~1 s a read)
            plans.OCR_CACHE = True
        # strict_done: done in the same plan counts only after a shell or applescript step that exits 0 and printed
        # what it checked; a wait_for does not count (plans.STRICT_DONE_SWAPS says so in the prompt)
        self.strict_done = strict_done
        self.max_batch = max(1, max_batch) if max_batch else None
        self.temperature, self.max_tokens, self.native_tools, self.system = temperature, max_tokens, native_tools, system
        self.screenshot_each_action, self.end_on_text, self.screenshot_action = (screenshot_each_action, end_on_text,
                                                                                 screenshot_action)
        self.model_size = model_size
        self.cache = self.claude if cache_breakpoints is None else cache_breakpoints
        self.tools: dict[str, Tool] = {}
        for t in tools or []:
            if t.name == "computer" or t.name in self.tools:
                raise ValueError(f"tool name {t.name!r} is taken")
            self.tools[t.name] = t

    @classmethod
    def reference(cls, model: str | None = None, base_url: str | None = None, api_key: str | None = None,
                  **kw) -> "Harness":
        """Anthropic's computer-use reference loop (see the module docstring)."""
        opts = dict(image_max=None, max_batch=None, max_tokens=4096, system=REFERENCE_SYSTEM,
                    screenshot_each_action=True, end_on_text=True, screenshot_action=True, profile="reference")
        opts.update(kw)
        return cls(model, base_url, api_key, **opts)

    def _asks(self, task: str) -> bool:
        """Whether a done without an answer gets one more turn for `task` (ask_answer)."""
        return asks_for_information(task) if self.ask_answer is None else bool(self.ask_answer)

    def run(self, task: str, env: Env, max_steps: int = 40, on_step: Callable | None = None, *,
            timeout_s: float | None = None, cancel: threading.Event | None = None,
            raise_desktop_errors: bool = True, max_cost_usd: float | None = None, max_requests: int | None = None,
            record_dir: str | os.PathLike | None = None, requirements: list[dict] | None = None) -> RunResult:
        """Run `task` on an attached desktop. on_step(turn, actions, timing) is called after each model turn: actions
        are the Action and ToolCall objects it ran, and timing its seconds, with timing["usage"] the run's usage so
        far (legato.Usage: tokens and cost) and timing["screenshot"] the saved screen's path with record_dir.
        result.status says how it ended (RunStatus); result.trace has one dict per turn.

        max_requests: maximum HTTP attempts to the built-in model clients, including planner calls and retries.
        A capped run skips speculative duplicate requests. Zero skips the run (status "max_requests").

        max_cost_usd: the run ends with status "max_cost" once the cost its model calls report reaches this. It is
        checked between model turns, so the run can pass it by one turn, and it counts only what the provider reports
        (OpenRouter does; a server that reports no cost never reaches it). record_dir: a folder (made if missing) that
        gets start.png and the screen after each turn as turn-001.png, turn-002.png, ...; each trace entry's
        "screenshot" is its path.

        timeout_s: a deadline for the whole run. It is checked between model turns, and each model call gets at most
        the time left; the result's status is then "timeout". cancel: a threading.Event; once it is set (from any
        thread) the run ends before its next model call with status "cancelled". Both keep the steps, actions and
        usage so far. raise_desktop_errors: a desktop that fails (a screenshot or an action raises) raises out of
        run(), as it always has; False returns it as a result with status "error" (what legato.run and `legato run`
        do). An exception raised by on_step is always raised. requirements: items ({id, text, values, status}) the
        run starts with, kept and checked as the planner's own (legato.requirements); result.requirements has them at
        the end."""
        res, t0 = RunResult(task), time.monotonic()
        self._timeouts, self._stats = {}, res.stats
        lim = _Limits(timeout_s, cancel, max_cost_usd, os.fspath(record_dir) if record_dir else None,
                      max_requests=max_requests)
        clients = [self.client]
        if self.planner is not None:
            clients.append(getattr(self.planner, "client", None))
        if max_requests is not None and any(not isinstance(c, PolicyClient) for c in clients):
            raise ValueError("max_requests requires the built-in model client for both the agent and any planner")
        clients = [c for c in clients if isinstance(c, PolicyClient)]
        tokens = [(c, c.request_budget.set(lim.budget)) for c in clients]
        for c in clients:
            c.deadline = lim.deadline
        mine: list = []                             # on_step raised: the caller's own exception, never a result

        def guarded(*a):
            try:
                return on_step(*a)
            except BaseException:
                mine.append(True)
                raise
        step = guarded if on_step is not None and not raise_desktop_errors else on_step
        try:
            with using(*clients), awake_for_run(env):
                if lim.hit(res):                        # cancelled or out of time before it started
                    pass
                elif self.planner is not None:
                    run_pointed(self, task, env, max_steps=max_steps, on_step=step, res=res, limits=lim,
                                requirements=requirements)
                else:
                    self._loop(task, env, max_steps, step, res, lim, requirements)
        except Exception as e:  # noqa: BLE001 - the desktop failed: returned with what was done so far, if asked
            if raise_desktop_errors or mine:
                raise
            res.status, res.error = "error", _desktop_error(e)
        finally:
            for c, token in reversed(tokens):
                c.request_budget.reset(token)
                c.deadline = None
            res.wall_s = time.monotonic() - t0
        if not res.error:                           # every run that is not done says why in `error`
            if res.status == "failed":
                res.error = res.answer or "the model called fail and gave no reason"
            elif res.status == "max_steps":
                res.error = f"max_steps ({max_steps}) ran out before the model called done"
        return res

    def _loop(self, task: str, env: Env, max_steps: int, on_step, res: RunResult, lim: _Limits,
              requirements: list[dict] | None = None) -> None:
        """run() without a planner: one model turn, then its actions, until done, fail or a limit."""
        res.status = "max_steps"                    # unless a turn ends it first
        obs = env.observe()
        ask = self._asks(task)
        if ask and self.ask_answer is None and ANSWER_NOTE not in task:
            task += ANSWER_NOTE                     # a question: the answer is asked for in done's text
        ep = self.begin(task, obs.screenshot)
        if requirements:
            ep.requirements.merge(requirements)
        lim.shot(obs.screenshot, "start.png")
        seen = obs.screenshot                       # the screenshot the model plans on
        idle = 0                                    # replies in a row with no action (end_fix)
        refusals: dict[str, int] = {}               # how often each impossible action was refused this run
        if self.plan_mode:                          # the text reader loads its model once (~10 s): during the first call
            threading.Thread(target=plans.warm_up, args=(obs.screenshot,), daemon=True).start()
        asked = -1                                  # the turn that asks for the answer a done left out (ask_answer)
        bounce = Bounce()
        for turn in range(max_steps):
            if lim.hit(res):
                if turn == asked:                   # it had called done: it ends done, without the answer
                    res.status, res.error = "done", None
                break
            try:
                plan = self.decide(ep)
            except PolicyError as e:
                _book(res.usage, error=e)
                if turn == asked:
                    res.status, res.error = "done", None
                elif not lim.hit(res):              # a call cut short by the deadline is a timeout
                    res.status, res.error = "error", str(e)[:500]
                break
            if turn == asked:                       # the done counts again only if this turn ends the run
                res.done, res.status = False, "max_steps"
            _book(res.usage, plan.rec)
            timing = {"model_s": plan.rec["s"], "act_s": 0.0, "settle_s": 0.0, "obs_s": 0.0}
            pngs, results, stale, ran, note, denied = [], [], False, [], None, None
            if self.plan_mode:
                try:
                    pngs, results = self._run_plan(plan, env, seen, timing)
                except Stopped as e:              # the person's stop, during a step
                    res.stopped, res.error = True, (str(e) if isinstance(e, NeedsYes) else f"stopped by the person: {e}")
                except Denied as e:               # the person's no to a step: the rest did not run
                    note = _refused(e) + _again(refusals, e)
                    denied = f"{'not possible' if isinstance(e, Unavailable) else 'not allowed'}: {e}"
                    obs = env.observe()
                    pngs, results = [obs.screenshot], []
                except Exception:                 # the desktop failed: the turn counts, then run() decides
                    res.steps += 1
                    res.timings.append(timing)
                    raise
                ran = list(plan.actions[: timing.get("plan_ran", 0)])
            for a in ([] if self.plan_mode else plan.actions):
                if isinstance(a, ToolCall):
                    t = time.monotonic()
                    results.append(f"{a.name} result:\n{self.call_tool(a)}")
                    timing["tool_s"] = timing.get("tool_s", 0.0) + time.monotonic() - t
                    stale = True    # a tool may have changed the screen
                    ran.append(a)
                    continue
                try:
                    obs = env.observe() if a is None else env.act(a)
                except Stopped as e:              # the person's stop: end here, with what was done so far
                    res.stopped, res.error = True, (str(e) if isinstance(e, NeedsYes) else f"stopped by the person: {e}")
                    break
                except Denied as e:               # the person's no: nothing ran; the model is told and chooses again
                    note = _refused(e) + _again(refusals, e)
                    denied = f"{'not possible' if isinstance(e, Unavailable) else 'not allowed'}: {a.describe()}"
                    obs = env.observe()
                    pngs.append(obs.screenshot)
                    stale = False
                    break
                except Exception:                 # the desktop failed: the turn and what ran count, then run() decides
                    res.steps += 1
                    res.actions += [x.describe() if x else "screenshot" for x in ran]
                    res.timings.append(timing)
                    raise
                ran.append(a)
                pngs.append(obs.screenshot)
                stale = False
                for k in ("act_s", "settle_s", "obs_s"):
                    timing[k] += env.last.get(k, 0.0)
            if stale and not res.stopped:
                obs = env.observe()
                pngs.append(obs.screenshot)
                timing["obs_s"] += env.last.get("obs_s", 0.0)
            silent = (not plan.actions and not plan.done and not plan.failed and not plan.cut_off
                      and not plan.rec.get("tool_calls") and not plans._objects(str(plan.rec.get("content") or "")))
            if self.end_fix:
                if silent:
                    idle += 1
                    refusal = ep.requirements.gate() if idle >= 2 and ep.requirements else None
                    if refusal:                     # finished, it says, with requirements still open
                        idle, results = 0, list(results or []) + [refusal]
                    elif idle >= 2:                 # it has said it is finished, twice, without the done action
                        plan.done, timing["ended"] = True, "no action twice"
                    else:
                        results = list(results or []) + [END_NOTE]
                else:
                    idle = 0
            elif silent and not self.native_tools:      # its call is text: one that can't be read looks like no answer
                results = list(results or []) + [END_NOTE]
            res.steps += 1
            res.actions += [a.describe() if a else "screenshot" for a in ran] + ([denied] if denied else [])
            if self.plan_mode and (plan.done or plan.failed):
                res.actions.append("done" if plan.done else "fail")
            res.timings.append(timing)
            if pngs:
                seen = pngs[-1]
            seconds = batch_seconds(timing)
            switching = bounce.batch(ran, pngs, seconds)
            res.stats["switch_only_s"] = round(bounce.switch_only_s, 2)
            res.stats["undo_bursts"] = bounce.undo_bursts
            _count_app(res.stats, env, seconds)
            if switching:
                results = list(results or []) + [switching]
            lim.step(res, timing, seen)
            entry = {"turn": turn, "say": " | ".join(plan.reply)[:600],
                     "actions": [a.describe() if a else "screenshot" for a in ran] + ([denied] if denied else []),
                     "done": plan.done, "failed": plan.failed, "s": round(plan.rec["s"], 2)}
            if results:
                entry["results"] = [str(r)[:300] for r in results]
            if timing.get("screenshot"):
                entry["screenshot"] = timing["screenshot"]
            res.trace.append(entry)
            if on_step:
                on_step(turn, ran, timing)
            if res.stopped:
                res.status = "stopped"
                break
            if note and (why := _refusals_end(refusals)):       # the same impossible action again, or many
                res.failed, res.status, res.error = True, "failed", why
                break
            if not note:                          # a "done" after an action that was not allowed does not count
                res.done, res.failed = plan.done, plan.failed
                if plan.done or plan.failed:
                    res.status = "done" if plan.done else "failed"
                    res.answer = _answer(plan.rec, plan.actions)
                    if plan.failed and not res.answer and refusals:    # it gave up without saying why: the refusal
                        res.error = f"not possible here: {list(refusals)[-1]}"
                    if not (plan.done and not res.answer and ask and asked < 0 and turn + 1 < max_steps):
                        break
                    asked, note = turn + 1, ANSWER_ASK       # one more turn to read the answer off the screen
            self.feed(ep, plan, pngs or [seen], results, note)
        reqs = ep.requirements
        res.requirements, res.refused_done = reqs.to_list(), reqs.refused
        if res.done and reqs:
            res.answer = f"{res.answer}\n\nRequirements:\n{reqs.summary()}".strip()


def _parse_pixels(args: dict, w: int, h: int) -> tuple[Action | None, str]:
    """Pixel coordinates of a w x h screenshot onto the same w x h screen."""
    return Harness("m", "http://x/v1", "", coords="pixels", model_size=None)._parse(args, Episode("", w, h, w, h))

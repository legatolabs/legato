"""Collect graded rollouts on desktops: the scheduler behind `legato rl collect`.

    from legato.rl import collect, PolicyConfig
    summary = collect(tasks, PolicyConfig(base_url, model, version="step-41"), out="runs/step-41",
                      desktops=16, group=8, oversample=0.25, max_inflight=32)

Each task gets `group` attempts (GRPO-style groups). With `oversample`, extra attempts start and the group closes
as soon as `group` of them finish; attempts still running are cancelled at their next step, so a few slow desktops
or slow model calls do not hold up the batch. One worker process per desktop; each keeps its desktop up between
rollouts (fast reset) and calls the policy through legato.rl.policy (logprobs, timeouts, admission cap).

Sampling: a temperature in PolicyConfig.temperature, in PolicyConfig.extra_body or in HarnessConfig.options applies to
every policy request (in that order); otherwise each harness keeps its own. With PolicyConfig.seed, each rollout gets
its own seed derived from it, the task and the attempt, and its requests carry that seed, then one more per request.
"""
from __future__ import annotations

import dataclasses
import hashlib
import importlib.util
import json
import math
import multiprocessing as mp
import os
import queue
import sys
import time
import traceback
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from legato.rl.policy import PolicyClient, PolicyConfig, PolicyError
from legato.rl.trajectory import SCHEMA, generated_text, store_request

PHASE_WAIT = {"after_reset": 60.0, "before_eval": 20.0}   # OSWorld's fixed waits; the ready signal ends them early


@dataclass
class DesktopConfig:
    backend: str = "osworld"          # "osworld" (Docker/QEMU VMs on a Linux host with KVM), "fake" (no VMs: wiring
                                      # and tests), "local" (this computer's screen, legato.rl.local) or your own class:
                                      # "path/to/file.py:Class" or "module:Class" (see Desktop)
    options: dict = field(default_factory=dict)   # keyword arguments for your own class, or for "local"
    osworld_path: str = ""            # an OSWorld checkout (desktop_env, mm_agents, evaluation_examples)
    ready_signal: bool = True         # wait for the screen instead of fixed sleeps
    fast_reset: bool = True           # keep the VM up and restore task state, instead of a snapshot revert
    fixed_wait_s: float = 0.0         # per-action sleep when ready_signal is off (OSWorld scripts use 0, 3 or 5)
    screen: tuple = (1920, 1080)
    fake: dict = field(default_factory=dict)   # fake backend: reward, reset_s, act_s, fail_reset_every (legato.rl.fake)


@dataclass
class HarnessConfig:
    name: str = "qwen"                # "qwen": OSWorld's QwenAgent; "legato": legato.Harness; "reference": Anthropic's
                                      # computer-use reference loop (legato.Harness.reference); "fake": tests
    image_max: int = 20               # screenshots kept in the prompt (keep-all held the prefix cache in our OSWorld study)
    fold_size: int = 10
    options: dict = field(default_factory=dict)   # extra legato.Harness keyword arguments (max_batch, coords, ...)


HARNESS_TEMPERATURE = {"legato": 0.0, "reference": 0.0, "fake": 1.0}   # each harness's own (qwen: OSWorld's QwenAgent)


class SetupError(RuntimeError):
    """collect() cannot start: the harness or desktop does not load here. Raised before any worker starts."""


class CollectError(RuntimeError):
    """collect() ran, but no rollout completed. `summary` is the batch's summary (also in summary.json)."""

    def __init__(self, message: str, summary: dict):
        super().__init__(message)
        self.summary = summary


NEEDS_LINUX = ("OSWorld runs its desktops as VMs on a Linux host with KVM"
               + ("" if sys.platform.startswith("linux") else f", so it cannot run on this machine ({sys.platform})")
               + "; to try legato rl without VMs pass --backend fake (docs/rl.md, \"Try it in two minutes\")")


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


class Code(str):
    """An action as pyautogui code (what OSWorld runs), carrying the parsed legato.Action it came from."""
    action: Any = None


BUILTIN_BACKENDS = ("osworld", "fake", "local")


def load_backend(spec: str) -> type:
    """The class named by `path/to/file.py:Class` or `module:Class`. Raises SetupError, in one line, when it cannot
    be loaded."""
    where, sep, name = spec.rpartition(":")
    if not sep or not where or not name:
        raise SetupError(f"--backend {spec}: use osworld, fake, local, path/to/file.py:Class or module:Class")
    try:
        if where.endswith(".py"):
            path = Path(where).expanduser().resolve()
            if not path.is_file():
                raise SetupError(f"--backend {spec}: no file {path}")
            mod_spec = importlib.util.spec_from_file_location(f"legato_rl_backend_{path.stem}", path)
            mod = importlib.util.module_from_spec(mod_spec)
            sys.modules[mod_spec.name] = mod
            mod_spec.loader.exec_module(mod)
        else:
            if "" not in sys.path and os.getcwd() not in sys.path:
                sys.path.insert(0, os.getcwd())          # a module beside the tasks file, as `python -m` would find it
            mod = importlib.import_module(where)
    except SetupError:
        raise
    except Exception as e:  # noqa: BLE001  the user's file: say what it raised, in one line
        raise SetupError(f"--backend {spec}: cannot import {where}: {type(e).__name__}: {str(e)[:200]}") from e
    cls = getattr(mod, name, None)
    if cls is None:
        raise SetupError(f"--backend {spec}: {where} has no {name}")
    missing = [m for m in ("reset", "observe", "act", "evaluate") if not callable(getattr(cls, m, None))]
    if missing:
        raise SetupError(f"--backend {spec}: {name} has no {', '.join(missing)} (the interface: legato.rl.Desktop)")
    return cls


def resolve_backend(spec: str) -> str:
    """A backend spec the worker processes can load from any directory: a file's path made absolute."""
    where, sep, name = spec.rpartition(":")
    return f"{Path(where).expanduser().resolve()}:{name}" if sep and where.endswith(".py") else spec


SPAWN_GUARD = ('each worker process imports your script again (the "spawn" start method, the default on macOS and '
               'Windows), so call collect() under `if __name__ == "__main__":`')


def given_temperature(policy: PolicyConfig, harness: HarnessConfig) -> float | None:
    """The temperature given for every request: PolicyConfig.temperature, else one in extra_body, else one in the
    harness options. None: each harness keeps its own."""
    for v in (policy.temperature, (policy.extra_body or {}).get("temperature"), harness.options.get("temperature")):
        if v is not None:
            return float(v)
    return None


def effective_temperature(policy: PolicyConfig, harness: HarnessConfig) -> float | None:
    """The temperature the policy's requests will carry (None: the harness or server decides)."""
    t = given_temperature(policy, harness)
    return t if t is not None else HARNESS_TEMPERATURE.get(harness.name)


def rollout_seed(seed: int, task_id: str, attempt: int) -> int:
    """A rollout's own seed: the same base seed, task and attempt give the same one, whatever the order or worker."""
    return int.from_bytes(hashlib.sha256(f"{seed}:{task_id}:{attempt}".encode()).digest()[:4], "big") & 0x3FFFFFFF


def _importable(name: str, path: str) -> bool:
    added = bool(path) and path not in sys.path
    if added:
        sys.path.insert(0, path)
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False
    finally:
        if added:
            sys.path.remove(path)


def preflight(desktop: DesktopConfig, harness: HarnessConfig) -> None:
    """Raise SetupError when the harness or the desktop cannot load on this machine, naming the fix."""
    if desktop.backend == "osworld" and not _importable("desktop_env", desktop.osworld_path):
        raise SetupError("the osworld backend (the default) needs OSWorld's desktop_env, which is not importable here: "
                         f"pass --osworld PATH (an OSWorld checkout). {NEEDS_LINUX}")
    if harness.name == "qwen" and not _importable("mm_agents", desktop.osworld_path):
        fix = ("--harness legato" if desktop.backend != "osworld"
               else "--osworld PATH (an OSWorld checkout), or --harness legato")
        raise SetupError(f"the qwen harness is OSWorld's QwenAgent, and OSWorld's mm_agents is not importable here; "
                         f"pass {fix}" + (f". {NEEDS_LINUX}" if desktop.backend == "osworld" else ""))
    if desktop.backend == "local":
        from legato.rl.local import check
        check(desktop, harness)
    elif desktop.backend not in BUILTIN_BACKENDS:
        load_backend(desktop.backend)


# ---------------------------------------------------------------- desktops

class OSWorldDesktop:
    """OSWorld DesktopEnv with legato's ready signal and fast reset (legato.rl.osworld_env)."""

    def __init__(self, cfg: DesktopConfig):
        for p in (cfg.osworld_path,):
            if p and p not in sys.path:
                sys.path.insert(0, p)
        from legato.rl.osworld_env import LegatoDesktopEnv
        self.cfg = cfg
        self.env = LegatoDesktopEnv(provider_name="docker", path_to_vm=None, action_space="pyautogui",
                                    screen_size=tuple(cfg.screen), headless=True, os_type="Ubuntu",
                                    require_a11y_tree=False, wait_mode="ready" if cfg.ready_signal else "fixed",
                                    reset_mode="revert")
        self.env.wait_mode = "ready" if cfg.ready_signal else "fixed"
        self.task_cfg, self.last_grade = None, None
        self.reward_source = "osworld evaluator"

    def reset(self, task: dict) -> dict:
        self.env.reset_mode = "fast" if self.cfg.fast_reset else "revert"
        self.env.timing = {}
        cfg = self._config(task)
        t = time.perf_counter()
        self.env.reset(task_config=cfg)
        self.instruction, self.task_cfg, self.last_grade = cfg["instruction"], cfg, None
        self.reward_source = "legato grader" if cfg.get("legato_grader") else "osworld evaluator"
        return dict(self.env.timing, total_s=time.perf_counter() - t)

    def _config(self, task: dict) -> dict:
        if "config" in task:
            cfg = dict(task["config"])
        else:
            p = Path(self.cfg.osworld_path) / "evaluation_examples" / "examples" / task["domain"] / f"{task['task_id']}.json"
            cfg = json.loads(p.read_text())
        cfg["_domain"] = task.get("domain", cfg.get("_domain", ""))
        return cfg

    def wait_after_reset(self) -> dict:
        return self.env.wait_phase(PHASE_WAIT["after_reset"])

    def observe(self) -> dict:
        return self.env._get_obs()

    def act(self, action) -> tuple[dict, bool, dict]:
        obs, _r, done, info = self.env.step(action, self.cfg.fixed_wait_s)
        return obs, bool(done), (info or {}).pop("legato", {})

    def wait_before_eval(self) -> dict:
        return self.env.wait_phase(PHASE_WAIT["before_eval"])

    def evaluate(self) -> float:
        g = (self.task_cfg or {}).get("legato_grader")
        if not g:                                     # an OSWorld task: OSWorld's own evaluator
            return float(self.env.evaluate())
        post = (self.task_cfg.get("evaluator") or {}).get("postconfig") or []
        if post:                                      # e.g. activate the app window and save
            self.env.setup_controller.setup(post, getattr(self.env, "enable_proxy", False))
        files = {name: self.env.controller.get_file(path) for name, path in g["files"].items()}
        from legato.rl.bench.office import grade
        score, self.last_grade = grade(g, files)
        return float(score)

    def close(self) -> None:
        self.env.close()


def make_desktop(cfg: DesktopConfig):
    if cfg.backend == "fake":
        from legato.rl.fake import FakeDesktop
        return FakeDesktop(cfg)
    if cfg.backend == "local":
        from legato.rl.local import LocalDesktop
        return LocalDesktop(**cfg.options)
    if cfg.backend != "osworld":
        return load_backend(cfg.backend)(**cfg.options)
    return OSWorldDesktop(cfg)


# ---------------------------------------------------------------- harnesses

class QwenHarness:
    """OSWorld's QwenAgent (prompting, history, action parsing) with its model call routed through PolicyClient."""

    def __init__(self, policy: PolicyClient, cfg: HarnessConfig, osworld_path: str = ""):
        if osworld_path and osworld_path not in sys.path:
            sys.path.insert(0, osworld_path)
        import mm_agents.qwen.main as QM
        from mm_agents.qwen import QwenAgent
        self.policy, self.calls = policy, []

        def call(payload, model, **kw):
            rec = policy.chat(payload["messages"], max_tokens=payload.get("max_tokens", kw.get("default_max_tokens")),
                              temperature=payload.get("temperature", kw.get("default_temperature")),
                              top_p=payload.get("top_p", kw.get("default_top_p")))
            self.calls.append((payload, rec))
            return rec["content"]
        QM.call_openai_compatible = call
        self.agent = QwenAgent(model=policy.cfg.model, base_url=policy.cfg.base_url, api_key=policy.cfg.api_key or "x",
                               image_max=cfg.image_max, fold_size=cfg.fold_size)

    def reset(self) -> None:
        self.agent.reset()

    def predict(self, instruction: str, obs: dict):
        self.calls = []
        response, actions = self.agent.predict(instruction, obs)
        return response, list(actions or []), self.calls


PYAUTOGUI_KEYS = {"return": "enter", "escape": "esc", "backspace": "backspace", "prior": "pageup", "next": "pagedown",
                  "super": "win", "control": "ctrl", "page_up": "pageup", "page_down": "pagedown"}


def _pg_key(k: str) -> str:
    k = PYAUTOGUI_KEYS.get(k.lower(), k)
    return k.lower() if len(k) > 1 or k.isalpha() else k


def to_pyautogui(a) -> Code:
    """A legato Action as OSWorld pyautogui code (or OSWorld's special tokens), with the Action in `.action`. None is
    the reference loop's screenshot action: a no-op, so the desktop returns a fresh screenshot."""
    code = Code(_pyautogui(a))
    code.action = a
    return code


def _pyautogui(a) -> str:
    if a is None:
        return "pass"
    t = a.type
    if t == "click":
        return f"pyautogui.click({a.x}, {a.y})"
    if t == "double_click":
        return f"pyautogui.doubleClick({a.x}, {a.y})"
    if t == "triple_click":
        return f"pyautogui.tripleClick({a.x}, {a.y})"
    if t == "right_click":
        return f"pyautogui.rightClick({a.x}, {a.y})"
    if t == "type":
        return f"pyautogui.write({a.text!r})"
    if t == "key":
        keys = [_pg_key(k) for k in (a.keys or "").split("+") if k]
        return f"pyautogui.press({keys[0]!r})" if len(keys) == 1 else f"pyautogui.hotkey({', '.join(map(repr, keys))})"
    if t == "scroll":
        n = int(a.amount or 3)
        at = f", x={a.x}, y={a.y}" if a.x is not None else ""
        if a.direction in ("left", "right"):
            return f"pyautogui.hscroll({n if a.direction == 'right' else -n}{at})"
        return f"pyautogui.scroll({n if a.direction == 'up' else -n}{at})"
    if t == "drag":
        return f"pyautogui.moveTo({a.x}, {a.y}); pyautogui.dragTo({a.x2}, {a.y2}, duration=0.5, button='left')"
    if t == "wait":
        return "time.sleep(1.0)"
    return {"done": "DONE", "fail": "FAIL"}.get(t, "pass")


class ComputerToolHarness:
    """legato.Harness (or its reference profile) on an OSWorld desktop. predict() returns pyautogui code; the rollout
    loop runs it and hands each resulting observation back through observed()."""

    def __init__(self, policy: PolicyClient, cfg: HarnessConfig):
        from legato.harness import Harness
        c = policy.cfg
        kw = dict(step_timeout_s=c.timeout_s, retries=c.retries, extra_body=c.extra_body, **cfg.options)
        make = Harness.reference if cfg.name == "reference" else Harness
        self.h = make(c.model, c.base_url, c.api_key, **kw)
        self.h.client.close()
        self.h.client = policy                    # the scheduler's client: admission cap, retries, timing
        self.ep = self.plan = None
        self.pngs: list = []

    def reset(self) -> None:
        self.ep = self.plan = None
        self.pngs = []

    def observed(self, obs: dict) -> None:
        self.pngs.append(obs["screenshot"])

    def predict(self, instruction: str, obs: dict):
        if self.ep is None:
            self.ep = self.h.begin(instruction, obs["screenshot"])
        else:
            self.h.feed(self.ep, self.plan, self.pngs or [obs["screenshot"]])
        self.pngs = []
        self.plan = p = self.h.decide(self.ep)
        actions = [to_pyautogui(a) for a in p.actions]
        if p.done or p.failed:
            from legato.actions import Action
            actions.append(to_pyautogui(Action("done" if p.done else "fail")))
        payload = {"messages": p.messages, "max_tokens": self.h.max_tokens, "temperature": self.h.temperature,
                   "top_p": None}
        return "\n".join(p.reply), actions, [(payload, p.rec)]


class PlannedHarness:
    """legato.Harness with a planner, in the planner-and-pointer style (legato.point), on an OSWorld desktop.

    HarnessConfig.options carries, beside Harness keyword arguments:
      "planner":   Planner fields: model, base_url, style ("point"), extra_body, max_steps, ..., and "api_key_env",
                   the name of the variable holding the planner's key (never the key itself)
      "max_calls": model calls a rollout may make, the planner's and the pointer's together (default 50)

    predict() gives the actions to run before the next look at the screen: one rollout step is a planner call and
    what follows it, or a thing the pointer had to find and the keys after it. So a rollout's --max-steps counts
    those, not model calls; set it well above max_calls. The policy (the rollout's model) is the pointer."""

    def __init__(self, policy: PolicyClient, cfg: HarnessConfig):
        from legato.delegate import Planner
        from legato.harness import Harness
        c, opts = policy.cfg, dict(cfg.options)
        spec = dict(opts.pop("planner"))
        self.max_calls = int(opts.pop("max_calls", 50))
        if spec.setdefault("style", "point") != "point":
            raise ValueError('legato.rl runs a planner in the "point" style only')
        key_env = spec.pop("api_key_env", "")
        spec.setdefault("api_key", os.environ.get(key_env, "") if key_env else "")
        self.h = Harness(c.model, c.base_url, c.api_key, planner=Planner(**spec), step_timeout_s=c.timeout_s,
                         retries=c.retries, extra_body=c.extra_body, **opts)
        self.h.client.close()
        self.h.client = policy                    # the scheduler's client: admission cap, retries, timing
        self.s = None
        self.told = 0                             # trace entries already handed to the rollout record

    def reset(self) -> None:
        self.s, self.told = None, 0

    def observed(self, obs: dict) -> None:
        if self.s is not None and self.s.running:
            self.s.ran(obs["screenshot"])

    def predict(self, instruction: str, obs: dict):
        from legato.point import Pointing
        if self.s is None:
            self.s = Pointing(self.h, instruction, obs["screenshot"], max_calls=self.max_calls, focus=False)
        acts = self.s.next(obs["screenshot"])
        actions = [to_pyautogui(a) for a in acts]
        if not acts:      # the planner ended the task; at the call limit the rollout ends and is graded as it stands
            actions = ["FAIL" if self.s.status == "fail" and not self.s.error else "DONE"]
        return self.s.error or self.s.status, actions, list(self.s.calls)

    def step_note(self) -> dict:
        """What the latest predict() did, for the rollout record: the new trace entries (planner calls with their
        actions, pointer calls, coordinates the planner gave) and the running call counts."""
        new, self.told = self.s.trace[self.told:], len(self.s.trace)
        return {"trace": new, "planner_calls": self.s.planner["calls"], "pointer_calls": self.s.pointer_calls,
                "end": self.s.error or self.s.status}


def make_harness(policy: PolicyClient, cfg: HarnessConfig, osworld_path: str):
    if cfg.name == "fake":
        from legato.rl.fake import FakeHarness
        return FakeHarness(policy, cfg)
    if cfg.name == "legato" and cfg.options.get("planner"):
        return PlannedHarness(policy, cfg)
    if cfg.name in ("legato", "reference"):
        return ComputerToolHarness(policy, cfg)
    return QwenHarness(policy, cfg, osworld_path)


# ---------------------------------------------------------------- one rollout

def run_rollout(desk, harness, job: dict, opts: dict, out: Path, cancelled) -> dict:
    rec = {"schema": SCHEMA, **{k: job[k] for k in ("rollout_id", "task_id", "domain", "group_id", "attempt")},
           "policy": {"model": opts["model"], "version": opts["version"]}, "status": "ok", "error": None,
           "reward": None, "steps": [], "t_start": time.time(),
           "sampling": {"seed": job.get("seed"), "temperature": None}}
    if job.get("retried_after"):                 # the desktop errors of this attempt's earlier tries
        rec["retried_after"] = list(job["retried_after"])
    t0 = time.perf_counter()
    timing = {"reset_s": 0.0, "wait_after_reset_s": 0.0, "model_s": 0.0, "act_s": 0.0, "wait_s": 0.0, "obs_s": 0.0,
              "wait_before_eval_s": 0.0, "eval_s": 0.0}
    try:
        r = desk.reset({**job["task"], "_attempt": job["attempt"]}) or {}
        timing["reset_s"] = r.get("total_s", 0.0) - r.get("base_s", 0.0) - r.get("watcher_s", 0.0)
        rec["reset"] = r
        harness.reset()
        w = desk.wait_after_reset() or {}
        timing["wait_after_reset_s"] = w.get("wait_s", 0.0)
        obs, done, i = desk.observe(), False, 0
        while not done and i < opts["max_steps"]:
            if cancelled():
                rec["status"] = "cancelled"
                break
            if opts.get("rollout_timeout_s") and time.perf_counter() - t0 > opts["rollout_timeout_s"]:
                rec["status"] = "truncated"
                break
            tp = time.perf_counter()
            try:
                response, actions, calls = harness.predict(desk.instruction, obs)
            except PolicyError as e:
                rec["status"], rec["error"] = "error", {"kind": "policy", "message": str(e)[:400]}
                break
            step = {"i": i, "t": time.time(), "predict_s": time.perf_counter() - tp, "actions": []}
            if hasattr(harness, "step_note"):
                step["harness"] = harness.step_note()
            if calls:
                payload, pc = calls[-1]
                shas, n_img = store_request(payload["messages"], out)
                sent = pc.get("sampling") or {k: payload.get(k) for k in ("temperature", "top_p")}   # what went out
                step["request"] = {"messages": shas, "n_images": n_img, "max_tokens": payload.get("max_tokens"),
                                   "temperature": sent.get("temperature"), "top_p": sent.get("top_p"),
                                   "seed": sent.get("seed")}
                lps = pc.get("logprobs") or []
                step["response"] = {k: pc.get(k) for k in ("content", "reasoning", "token_ids", "finish_reason")}
                step["response"]["logprobs"] = [round(x["lp"], 5) if x["lp"] is not None else None for x in lps] or None
                step["response"]["tokens"] = None if pc.get("token_ids") else ([x["t"] for x in lps] or None)
                step["model"] = {"s": sum(c[1]["s"] for c in calls), "calls": len(calls), "attempts": pc["attempts"],
                                 **pc["usage"]}
                if pc.get("retry_reasons"):     # why each earlier request of this call was sent again
                    step["model"]["retry_reasons"] = pc["retry_reasons"]
                if len(calls) > 1:              # several models in one step (a planner and a pointer): each call
                    step["model"]["each"] = [{"s": c[1]["s"], **c[1]["usage"]} for c in calls]
                if pc.get("tool_calls"):
                    step["response"]["tool_calls"] = pc["tool_calls"]
                text, covered = generated_text(pc.get("content"), pc.get("tool_calls"), [x["t"] for x in lps],
                                               bool(pc.get("token_ids") or lps))
                if text != (pc.get("content") or ""):
                    step["response"]["text"] = text        # the generated text, tool calls included
                step["response"]["tokens_cover_response"] = covered
                timing["model_s"] += step["model"]["s"]
            for a in actions:
                ta = time.perf_counter()
                obs, done, lg = desk.act(a)
                lg = lg or {}
                if hasattr(harness, "observed"):
                    harness.observed(obs)
                wt = lg.get("wait") or {}
                parsed = getattr(a, "action", None)
                step["actions"].append({"action": str(a)[:300],
                                        **({"parsed": parsed.to_dict()} if hasattr(parsed, "to_dict") else {}),
                                        "step_s": time.perf_counter() - ta,
                                        "act_s": lg.get("act_s"), "wait_s": wt.get("wait_s"), "ready_s": wt.get("ready_s"),
                                        "obs_s": lg.get("obs_s")})
                timing["act_s"] += lg.get("act_s") or 0.0
                timing["wait_s"] += wt.get("wait_s") or 0.0
                timing["obs_s"] += lg.get("obs_s") or 0.0
                if done:
                    break
            rec["steps"].append(step)
            i += 1
        if rec["status"] in ("ok", "truncated"):
            w = desk.wait_before_eval() or {}
            timing["wait_before_eval_s"] = w.get("wait_s", 0.0)
            te = time.perf_counter()
            rec["reward"] = float(desk.evaluate())
            rec["reward_source"] = getattr(desk, "reward_source", "") or opts.get("backend") or type(desk).__name__
            timing["eval_s"] = time.perf_counter() - te
            if getattr(desk, "last_grade", None) is not None:
                rec["grade"] = desk.last_grade
    except Exception as e:  # noqa: BLE001  the desktop failed: an infrastructure error, retried by the scheduler
        rec["status"], rec["error"] = "error", {"kind": "env", "message": f"{type(e).__name__}: {str(e)[:300]}",
                                                "trace": traceback.format_exc()[-1200:]}
    timing["total_s"] = time.perf_counter() - t0
    rec["timing"], rec["n_steps"], rec["t_end"] = timing, len(rec["steps"]), time.time()
    temps = sorted({s["request"]["temperature"] for s in rec["steps"] if s.get("request")}, key=str)
    rec["sampling"]["temperature"] = temps[0] if len(temps) == 1 else (temps or None)
    return rec


# ---------------------------------------------------------------- scheduler

def plan_jobs(tasks: list[dict], group: int, oversample: float, version: str, seed: int | None = None) -> list[dict]:
    n = group + int(math.ceil(group * oversample))
    jobs = []
    for gi, t in enumerate(tasks):
        tid = str(t["task_id"])
        for k in range(n):
            jobs.append({"rollout_id": f"{tid}.{version}.{k}", "task_id": tid, "domain": t.get("domain", ""),
                         "group_id": f"{tid}@{version}", "gidx": gi, "attempt": k, "task": t,
                         "seed": None if seed is None else rollout_seed(seed, tid, k)})
    # attempts of one task go to different desktops at the same time: round-robin by attempt, then task
    jobs.sort(key=lambda j: (j["attempt"], j["gidx"]))
    return jobs


def _worker(idx, jobs, results_path, lock, done_counts, group, sem, pcfg, dcfg, hcfg, opts, out, errors=None):
    out = Path(out)
    desk = harness = None
    try:
        try:
            policy = PolicyClient(PolicyConfig(**pcfg), semaphore=sem)
            desk = make_desktop(DesktopConfig(**dcfg))
            harness = make_harness(policy, HarnessConfig(**hcfg), dcfg.get("osworld_path", ""))
        except Exception as e:  # noqa: BLE001  tell the scheduler why this worker could not start, then fail as before
            if errors is not None:
                errors.put(f"worker {idx} could not start: {type(e).__name__}: {str(e)[:300]}")
            raise
        while True:
            try:
                job = jobs.get(timeout=2)
            except queue.Empty:
                return
            g = job["gidx"]
            if done_counts[g] >= group:
                rec = {"schema": SCHEMA, **{k: job[k] for k in ("rollout_id", "task_id", "domain", "group_id", "attempt")},
                       "policy": {"model": pcfg["model"], "version": pcfg["version"]}, "status": "skipped", "steps": []}
            else:
                if job.get("seed") is not None:
                    policy.reseed(job["seed"])
                rec = run_rollout(desk, harness, job, opts, out, cancelled=lambda: done_counts[g] >= group)
                if rec["status"] == "error" and rec["error"]["kind"] == "env" and job.get("retry", 0) < opts["env_retries"]:
                    jobs.put({**job, "retry": job.get("retry", 0) + 1,   # infrastructure failure: run it again
                              "retried_after": [*job.get("retried_after", []), rec["error"]["message"]]})
                    rec["status"] = "retried"
                elif rec["status"] in ("ok", "truncated"):
                    with lock:
                        if done_counts[g] >= group:
                            rec["status"] = "surplus"            # finished after its group closed
                        else:
                            done_counts[g] += 1
            rec["worker"] = idx
            with lock:
                with open(results_path, "a") as f:
                    f.write(json.dumps(rec) + "\n")
    finally:
        for x in (desk,):
            try:
                if x is not None:
                    x.close()
            except Exception:  # noqa: BLE001
                pass


def collect(tasks: list[dict], policy: PolicyConfig, out: str | Path, desktops: int = 4, group: int = 4,
            oversample: float = 0.0, max_steps: int = 15, max_inflight: int | None = None,
            rollout_timeout_s: float | None = None, env_retries: int = 1, desktop: DesktopConfig | None = None,
            harness: HarnessConfig | None = None, start_stagger_s: float | None = None) -> dict:
    """Run every task `group` times (plus oversampled attempts) across `desktops` workers; write rollouts.jsonl,
    images/, progress.json and summary.json to `out`; return the summary. Raises SetupError, before any worker
    starts, when the harness or desktop cannot load here, and CollectError when no rollout completed.

    start_stagger_s: seconds between starting one worker and the next, so VMs do not all boot at once (default 2 for
    the osworld backend, 0 otherwise). The workers start in child processes that import your script again on macOS
    and Windows: call collect() under `if __name__ == "__main__":`."""
    from legato.rl.profile import summarize, wall_clock
    if getattr(mp.current_process(), "_inheriting", False):   # a worker importing the script that called us
        raise RuntimeError(f"collect() ran while a worker process was starting: {SPAWN_GUARD}")
    desktop, harness = desktop or DesktopConfig(), harness or HarnessConfig()
    desktop = dataclasses.replace(desktop, backend=resolve_backend(desktop.backend))
    if start_stagger_s is None:
        start_stagger_s = 2.0 if desktop.backend == "osworld" else 0.0
    preflight(desktop, harness)
    if desktop.backend == "local" and desktops != 1:
        raise SetupError("--backend local drives this computer's one screen: pass --desktops 1")
    t = given_temperature(policy, harness)
    if t is not None and policy.temperature is None:          # given in extra_body or the harness options
        policy = dataclasses.replace(policy, temperature=t)
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    jobs = plan_jobs(tasks, group, oversample, policy.version, seed=policy.seed)
    ctx = mp.get_context("fork" if sys.platform.startswith("linux") else "spawn")
    q, lock, errors = ctx.Queue(), ctx.Lock(), ctx.SimpleQueue()
    done_counts = ctx.Array("i", len(tasks), lock=False)
    sem = ctx.BoundedSemaphore(max_inflight) if max_inflight else None
    for j in jobs:
        q.put(j)
    opts = {"max_steps": max_steps, "rollout_timeout_s": rollout_timeout_s, "env_retries": env_retries,
            "model": policy.model, "version": policy.version, "backend": desktop.backend}
    results = out / "rollouts.jsonl"
    t_start = time.time()
    meta = {"started": t_start, "tasks": len(tasks), "group": group, "oversample": oversample,
            "jobs": len(jobs), "desktops": desktops, "max_steps": max_steps, "max_inflight": max_inflight,
            "start_stagger_s": start_stagger_s,
            "policy": {k: v for k, v in asdict(policy).items() if k != "api_key"},
            "desktop": asdict(desktop), "harness": asdict(harness)}
    (out / "run.json").write_text(json.dumps(meta, indent=1, default=str))
    procs = []
    for i in range(desktops):
        p = ctx.Process(target=_worker, args=(i, q, str(results), lock, done_counts, group, sem, asdict(policy),
                                              asdict(desktop), asdict(harness), opts, str(out), errors))
        p.start()
        procs.append(p)
        if i < desktops - 1:
            time.sleep(start_stagger_s)
    t_progress = 0.0
    while any(p.is_alive() for p in procs):
        if time.time() - t_progress >= 5:
            t_progress = time.time()
            n = sum(1 for _ in open(results)) if results.exists() else 0
            (out / "progress.json").write_text(json.dumps({
                "written": n, "jobs": len(jobs), "elapsed_s": round(time.time() - t_start),
                "groups_closed": sum(1 for c in done_counts if c >= group), "groups": len(tasks),
                "alive": sum(p.is_alive() for p in procs)}))
        time.sleep(0.2)
    for p in procs:
        p.join()
    q.cancel_join_thread()                  # jobs left by workers that failed: do not wait to flush them at exit
    from legato.rl.trajectory import read_rollouts
    rs = read_rollouts(out)
    summary = summarize(rs, wall_s=wall_clock(rs, t_start), group=group)
    (out / "summary.json").write_text(json.dumps(summary, indent=1))
    (out / "progress.json").write_text(json.dumps({"finished": True, "elapsed_s": round(time.time() - t_start)}))
    if not summary["completed"]:
        raise CollectError(_no_rollout(rs, summary, procs, errors, ctx), summary)
    return summary


def _no_rollout(rs: list, summary: dict, procs: list, errors, ctx) -> str:
    """Why no rollout completed, in one line."""
    errs = []
    while not errors.empty():
        errs.append(errors.get())
    if errs:
        return f"no rollout completed: {errs[0]}"
    if not rs:
        if all(p.exitcode for p in procs) and ctx.get_start_method() == "spawn":
            return f"no rollout completed: every worker exited before it started; {SPAWN_GUARD}"
        return "no rollout was written: every worker stopped before its first rollout (its error is above)"
    err = next((r["error"]["message"] for r in rs if r.get("error")), "")
    status = ", ".join(f"{k} {v}" for k, v in summary["status"].items())
    return f"no rollout completed ({status})" + (f"; first error: {err}" if err else "")

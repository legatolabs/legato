"""The hosted API opens one stateful session per task. Supply a Legato Cloud API key and optionally a model ID from
`GET /v1/models`. Omit the model to use the service default.

    from legato.desktops import hosted
    agent = hosted.Agent(task="Add a Total row", api_key="lg_...")
    action = agent.step(png_bytes)            # the server keeps the history warm; you send only the new screen

    result = hosted.run("Add a Total row", e2b_sandbox, api_key="lg_...")
"""
from __future__ import annotations

import base64
import os
import time
from dataclasses import dataclass, field

import httpx

from legato.actions import Action
from legato.desktops.env import Env, attach, png_size
from legato.safety import Denied, Stopped

DEFAULT_BASE = "https://legato.computer/api"
MODEL = "legato/qwen3.8-27b-cu"


class LegatoError(RuntimeError):
    pass


def _client(base_url: str | None, api_key: str | None, timeout: float) -> tuple[httpx.Client, str]:
    key = api_key or os.environ.get("LEGATO_API_KEY")
    if not key:
        raise LegatoError("no API key: pass api_key= or set LEGATO_API_KEY")
    base = (base_url or os.environ.get("LEGATO_BASE_URL") or DEFAULT_BASE).rstrip("/")
    # Keep a connection across desktop actions while retaining HTTPX's standard pool sizes.
    limits = httpx.Limits(max_connections=100, max_keepalive_connections=20, keepalive_expiry=30)
    return httpx.Client(base_url=base, headers={"Authorization": f"Bearer {key}"},
                        timeout=httpx.Timeout(timeout, connect=15), http2=False, limits=limits), base


def _check(r: httpx.Response) -> dict:
    try:
        d = r.json()
    except ValueError:
        raise LegatoError(f"HTTP {r.status_code}: {r.text[:200]}") from None
    if r.status_code >= 400:
        e = d.get("error") if isinstance(d, dict) else None
        msg = e.get("message") if isinstance(e, dict) else str(d)[:200]
        raise LegatoError(f"HTTP {r.status_code}: {msg}")
    return d


class Agent:
    """One task = one server-side session. The server keeps the model's view of the history on the GPU and prepares
    the next request while your screen settles. first_step_on_open controls whether to send the initial screenshot
    when creating the session. By default only the official Legato Cloud endpoint uses this shortcut."""

    def __init__(self, task: str, api_key: str | None = None, base_url: str | None = None, max_steps: int = 50,
                 timeout: float = 120.0, *, model: str | None = None, first_step_on_open: bool | None = None):
        self.task, self.max_steps = task, max_steps
        self.model = model
        self.http, self.base = _client(base_url, api_key, timeout)
        if first_step_on_open is None:
            endpoint = httpx.URL(self.base)
            first_step_on_open = endpoint.port in (None, 443) and endpoint.copy_with(port=None) == httpx.URL(DEFAULT_BASE)
        self.first_step_on_open = first_step_on_open
        self.session_id: str | None = None
        self.steps = 0
        self.model_s: list[float] = []

    def _open(self, width: int, height: int, first_step: dict) -> dict:
        body = {"task": self.task, "screen": {"width": width, "height": height}, "max_steps": self.max_steps}
        if self.first_step_on_open:
            body["first_step"] = first_step
        if self.model is not None:
            body["model"] = self.model
        response = self.http.post("/v1/sessions", json=body)
        if self.first_step_on_open and response.is_error:
            # The gateway may have allocated the session before first-step inference failed.
            self.session_id = response.headers.get("X-Legato-Session-Id")
        d = _check(response)
        self.session_id = d["session_id"]
        return d

    def step(self, screenshot: bytes, result: str | None = None) -> Action:
        body = {"screenshot": base64.b64encode(screenshot).decode()}
        if result is not None:
            body["result"] = result
        opened = self._open(*png_size(screenshot), body) if self.session_id is None else {}
        if self.first_step_on_open and "first_step" in opened:
            d = opened["first_step"]
        else:  # older servers return only the session ID
            d = _check(self.http.post(f"/v1/sessions/{self.session_id}/step", json=body))
        self.steps = d.get("step", self.steps + 1)
        self.model_s.append(float((d.get("timing") or {}).get("model_s") or 0.0))
        return Action.from_dict(d["action"])

    def close(self) -> None:
        if self.session_id:
            try:
                self.http.delete(f"/v1/sessions/{self.session_id}")
            except httpx.HTTPError:
                pass
            self.session_id = None
        self.http.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


@dataclass
class Result:
    done: bool
    steps: int
    wall_s: float
    actions: list[str] = field(default_factory=list)
    timings: list[dict] = field(default_factory=list)
    stopped: bool = False       # the person stopped the run (legato.safety.Stopped)
    answer: str = ""            # text from the terminal done or fail action, when provided

    @property
    def mean_step_s(self) -> float:
        return self.wall_s / self.steps if self.steps else 0.0


def run(task: str, sandbox=None, *, env: Env | None = None, api_key: str | None = None, base_url: str | None = None,
        max_steps: int = 30, on_step=None, model: str | None = None, first_step_on_open: bool | None = None) -> Result:
    """Run a task on an attached sandbox. on_step(i, action, timing) is called after each applied action.
    The official Legato Cloud endpoint receives the first screenshot at session creation. Set first_step_on_open
    to False to disable this, or True for a compatible private endpoint. Older gateways receive the image again
    in the first ordinary step."""
    env = env or attach(sandbox)
    t0 = time.monotonic()
    res = Result(False, 0, 0.0)
    with Agent(task, api_key=api_key, base_url=base_url, max_steps=max_steps, model=model,
               first_step_on_open=first_step_on_open) as agent:
        obs, said = env.observe(), None
        for i in range(max_steps):
            t = time.monotonic()
            a = agent.step(obs.screenshot, said)
            said = None
            model_s = time.monotonic() - t
            res.actions.append(a.describe())
            if a.done:
                res.done = a.type == "done"
                res.answer = a.text or ""
                res.timings.append({"model_s": model_s})
                res.steps = i + 1
                break
            try:
                obs = env.act(a)
            except Stopped:                       # the person's stop
                res.stopped, res.steps = True, i + 1
                break
            except Denied as e:                   # the person's no: the action did not run, and the model is told
                res.actions[-1] = f"not allowed: {res.actions[-1]}"
                obs, said = env.observe(), f"not run: the person at this computer did not allow it ({e})"
            timing = {"model_s": model_s, **env.last}
            res.timings.append(timing)
            res.steps = i + 1
            if on_step:
                on_step(i, a, timing)
    res.wall_s = time.monotonic() - t0
    return res

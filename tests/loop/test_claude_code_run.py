"""Whole runs with the claude-code provider: Legato's loop on a fake desktop, answered by the fake `claude` of
test_claude_code.py. Each run uses one process and leaves none behind, however it ends."""
from __future__ import annotations

import json
import sys
import threading
import time

import pytest

import legato
from legato import app_engine
from legato.agent import agent_for
from legato.app_engine import Run
from legato.claude_code import make_client, using
from legato.config import CLAUDE_CODE_URL, Config, save
from legato.loop.delegate import Planner
from legato.loop.harness import Harness
from legato.model import PolicyConfig, PolicyError
from test_app_engine import FakeLink, ScriptEnv
from test_claude_code import FAKE, FIRST, exe, fake, gone, image, removed, said, text, user, words  # noqa: F401
import test_harness

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the fake claude is a #! script")

MODEL = "claude-sonnet-5-5"


def fake_env(log: list, w: int = 1280, h: int = 800):
    env = test_harness.fake_env(log, w, h)
    env.fixed_wait_s = 0.0
    return env


def act(**action) -> dict:
    return {"reply": json.dumps(action)}


def plan(*steps: dict, **fields) -> dict:
    return {"reply": json.dumps({"steps": list(steps), **fields})}


def click(x: int = 640, y: int = 400) -> dict:
    return act(action="left_click", coordinate=[x, y])


def none_left(fake) -> bool:
    return all([gone(s["pid"]) and removed(s["cwd"]) for s in fake.starts])


def images(content: list) -> int:
    return sum(b["type"] == "image" for b in content)


# ------------------------------------------------------------ whole runs
def test_a_run_clicks_and_finishes_in_one_process(fake):
    fake.steps(click(), act(action="type", text="42"), act(action="done", text="It says 42"))
    log = []
    env = fake_env(log)
    h = agent_for(env, provider="claude-code")
    assert (h.model, h.native_tools, h.coords, h.image_max, h.fold) == (MODEL, False, "pixels", 20, 10)
    res = h.run("Enter 42", env, max_steps=5)
    assert (res.status, res.answer, res.steps) == ("done", "It says 42", 3) and res.usage["prompt"] == 375
    assert [a.type for a in log] == ["click", "type"] and (log[0].x, log[0].y) == (640, 400)
    assert len(fake.starts) == 1 and len(fake.log("auth")) == 1 and none_left(fake)
    system = fake.starts[0]["system"]
    assert "This model has no tool calling here" in system and "Enter 42" in words(fake.got[0])
    assert [images(g) for g in fake.got] == [1, 1, 1]               # each turn is sent alone
    # the same Harness again
    fake.steps({}, {}, {}, click(), act(action="done", text="again"))
    assert h.run("Enter 42", env).answer == "again" and len(fake.starts) == 2 and none_left(fake)


def invoke(name: str = "computer", **params) -> str:
    return (f'<invoke name="{name}">\n' + "".join(f'<parameter name="{k}">{v}</parameter>\n' for k, v in params.items())
            + "</invoke>")


@pytest.mark.parametrize("opts", [{}, {"end_fix": True}, {"plan": True, "model_size": None}])
def test_actions_written_as_claudes_own_tool_calls_run(fake, opts):
    """What Claude Code wrote on a cloud desktop: no action ran, and the model took the desktop for frozen (#237)."""
    fake.steps({"reply": "Opening it.\n\n" + invoke(action="left_click", coordinate="[640, 400]") + "\n"
                         + invoke(action="type", text="42")},
               {"reply": invoke(action="done", text="It says 42")})
    log = []
    env = fake_env(log)
    res = agent_for(env, provider="claude-code", **opts).run("Enter 42", env, max_steps=4)
    assert (res.status, res.steps) == ("done", 2) and res.answer.startswith("It says 42")
    assert [(a.type, a.x, a.y, a.text) for a in log] == [("click", 640, 400, None), ("type", None, None, "42")]


def test_a_reply_with_no_action_is_told_so(fake):
    fake.steps({"reply": "I will click Save now."}, act(action="done", text="Saved"))
    env = fake_env([])
    res = agent_for(env, provider="claude-code").run("Save it", env, max_steps=4)
    assert (res.status, res.steps) == ("done", 2) and "Your last reply had no action" in words(fake.got[1])


@pytest.mark.parametrize("opts", [{}, {"plan": True, "model_size": None}])
@pytest.mark.parametrize("call", [json.dumps({"action": "wait"}), invoke(action="wait")])
def test_what_it_read_outlives_its_screenshot(fake, opts, call):
    """A note beside an action was dropped, so a long run forgot what it had read with the screenshots (#239)."""
    fake.steps(*[{"reply": f"Page {n}: {n + 10} in stock.\n{call}"} for n in range(1, 5)], act(action="done", text="Done"))
    env = fake_env([])
    h = agent_for(env, provider="claude-code", image_max=2, fold=1, **opts)
    assert h.run("Read the pages", env, max_steps=6).status == "done"
    last = words(fake.got[-1])
    assert "(older screenshot omitted)" in last and all(f"Page {n}: {n + 10} in stock." in last for n in range(1, 5))


def test_legato_run_with_the_saved_provider(fake):
    save(Config(provider="claude-code", model=MODEL, base_url=CLAUDE_CODE_URL, tool_calls="json"))
    fake.steps(click(), act(action="done", text="Done it"))
    log = []
    res = legato.run("Press it", fake_env(log))
    assert (res.status, res.answer, len(log)) == ("done", "Done it", 1)
    assert len(fake.starts) == 1 and none_left(fake)


def test_plan_mode_keeps_one_process_as_requirements_change(fake):
    item = {"id": "R1", "text": "42 is entered", "status": "todo"}
    fake.steps(plan({"action": "left_click", "coordinate": [640, 400]}, {"action": "type", "text": "42"}, requirements=[item]),
               plan({"action": "key", "keys": "ctrl+s"},
                    requirements=[{"id": "R1", "status": "verified", "evidence": "the field shows 42"}]),
               plan({"action": "done", "text": "Entered"}))
    log = []
    env = fake_env(log)
    h = agent_for(env, provider="claude-code", plan=True, model_size=None)
    res = h.run("Enter 42", env)
    assert (res.status, res.steps) == ("done", 3) and res.answer.startswith("Entered")
    assert [a.type for a in log] == ["click", "type", "key"] and res.requirements[0]["status"] == "verified"
    assert len(fake.starts) == 1 and none_left(fake)
    shown = [[ln for ln in words(g).splitlines() if ln.startswith("R1") or "[R1" in ln or "- R1" in ln] for g in fake.got]
    assert not shown[0] and len(shown[1]) == len(shown[2]) == 1     # each change is in the turn after it
    assert "todo" in shown[1][0] and "verified" in shown[2][0]


def test_a_planner_and_a_pointer_on_claude_code(fake):
    fake.steps({"reply": json.dumps({"status": "continue", "actions": [{"click": "the Save button"}]})},
               {"reply": '{"found": true, "coordinate": [640, 400]}'},
               {"reply": json.dumps({"status": "done", "actions": [], "answer": "Saved"})})
    log = []
    h = Harness(MODEL, CLAUDE_CODE_URL, "", planner=Planner(MODEL, CLAUDE_CODE_URL))
    res = h.run("Save it", fake_env(log))
    assert (res.status, res.answer) == ("done", "Saved") and [(a.x, a.y) for a in log] == [(640, 400)]
    systems = [s["system"] for s in fake.starts]
    assert "write the `act` call as one JSON object" in systems[0] and "Answer with JSON only" in systems[1]
    assert none_left(fake)


def test_a_long_run_starts_again_only_when_screenshots_are_dropped(fake):
    fake.steps(*[click()] * 29, act(action="done"))
    env = fake_env([])
    res = agent_for(env, provider="claude-code").run("Click", env)
    assert res.status == "done" and res.steps == 30 and none_left(fake)
    sent = [images(g) for g in fake.got]
    assert len(fake.starts) == 2 and sent == [1] * 20 + [11] + [1] * 9      # never over 20 in one conversation


def test_options_win_and_other_providers_are_as_they_were():
    env = fake_env([])
    h = agent_for(env, provider="claude-code", image_max=6, fold=3, native_tools=True, hedge_after_s=1.0)
    assert (h.image_max, h.fold) == (6, 3) and h.native_tools is False and h.hedge_after_s is None
    short = Harness("opus", CLAUDE_CODE_URL, "")                    # a short name is Claude all the same
    assert short.coords == "pixels" and short._size(2560, 1600) == (1280, 800)
    h = agent_for(env, model=MODEL, base_url="http://x/v1", api_key="k", hedge_after_s=1.0)
    assert (h.image_max, h.fold, h.native_tools, h.hedge_after_s) == (8, 4, True, 1.0)


# ------------------------------------------------------------ the process ends with the run, however it ends
@pytest.mark.parametrize("how, status", [("cancel", "cancelled"), ("max_steps", "max_steps"), ("model", "error"),
                                         ("desktop", "error"), ("timeout", "timeout"), ("caller", None)])
def test_the_process_ends_with_the_run(fake, how, status):
    fake.steps(click(), {"cancel": {}, "model": {"result": {"is_error": True, "result": "API Error: 400"}},
                         "timeout": {"hang": 1}}.get(how, click()))
    log, cancel = [], threading.Event()
    env = fake_env(log)
    if how == "desktop":
        env.act = lambda a: 1 / 0

    def on_step(*a):
        if how == "cancel":
            cancel.set()
        if how == "caller":
            raise KeyError("the caller's own")
    h = agent_for(env, provider="claude-code")
    kw = dict(on_step=on_step, cancel=cancel, raise_desktop_errors=False, max_steps=2 if how == "max_steps" else 9,
              timeout_s=2.5 if how == "timeout" else None)
    t = time.monotonic()
    if how == "caller":
        with pytest.raises(KeyError):
            h.run("Click", env, **kw)
    else:
        assert h.run("Click", env, **kw).status == status
    assert time.monotonic() - t < 6 and h.client._process is None and len(fake.starts) == 1 and none_left(fake)


def test_a_claude_slow_to_exit_does_not_hold_the_run(tmp_path, monkeypatch, fake):
    """The real one takes about a second after SIGTERM."""
    slow = tmp_path / "slow"
    slow.write_text(FAKE.replace("for line in", "import signal\nsignal.signal(signal.SIGTERM, lambda *a: "
                                 "(time.sleep(1), os._exit(0)))\nfor line in", 1))
    slow.chmod(0o755)
    monkeypatch.setenv("LEGATO_CLAUDE_PATH", str(slow))
    fake.steps({})
    c = make_client(PolicyConfig(CLAUDE_CODE_URL, MODEL))
    with using(c):
        c.chat(FIRST)
        t = time.monotonic()
    assert time.monotonic() - t < 0.5 and none_left(fake)


def test_an_http_client_stays_open_after_a_run():
    h = Harness("m", "http://localhost:1/v1", "")
    h.run("t", fake_env([]), max_requests=0)
    assert not h.client.http.is_closed


def test_overlapping_uses_end_with_the_last(fake):
    c = make_client(PolicyConfig(CLAUDE_CODE_URL, MODEL))
    with using(c, None):
        with using(c):
            c.chat(FIRST)
        c.chat(FIRST + [said("reply 1"), user(image(1))])
        assert len(fake.starts) == 1
    assert none_left(fake)


def test_one_off_checks_end_theirs(fake):
    fake.steps(act(action="left_click", coordinate=[600, 125]), {"reply": "Red."},
               {"result": {"is_error": True, "result": "API Error: 400"}}, {"reply": "ok"})
    r = legato.config.check_model(MODEL, CLAUDE_CODE_URL)
    assert r["ok"] and r["tool_calls"] == "json" and none_left(fake)
    assert app_engine.test_connection({"model": MODEL, "base_url": CLAUDE_CODE_URL})["sees_images"] and none_left(fake)
    r = legato.config.check_model(MODEL, CLAUDE_CODE_URL)           # and the second call, which says what is wrong
    assert not r["ok"] and r["answers"] and len(fake.got) == 4 and none_left(fake)


# ------------------------------------------------------------ the Mac app's engine
def app_run(tmp_path) -> Run:
    msg = {"id": "r", "task": "Press it", "model": MODEL, "base_url": CLAUDE_CODE_URL, "plan": False,
           "runs_dir": str(tmp_path / "runs")}
    return Run(FakeLink(), msg, env_factory=lambda run: ScriptEnv())


def test_an_app_run_ends_its_process(fake, tmp_path):
    fake.steps(click(3, 4), act(action="done", text="Pressed"))
    rec = app_run(tmp_path)()
    assert (rec["status"], rec["message"], rec["steps"]) == ("done", "Pressed", 2)
    assert len(fake.starts) == 1 and none_left(fake)


def test_stop_in_the_app_ends_the_run_at_once_and_cuts_the_call(fake, tmp_path):
    fake.steps({"hang": 1})
    run, out = app_run(tmp_path), []
    t = threading.Thread(target=lambda: out.append(run()))
    t.start()
    while not fake.got:
        time.sleep(0.01)
    stopped = time.monotonic()
    run.stopping = True
    t.join(10)
    assert out[0]["status"] == "stopped" and time.monotonic() - stopped < 1
    assert none_left(fake) and len(fake.starts) == 1


def test_a_call_that_starts_after_stop_is_ended_too(fake, tmp_path, monkeypatch):
    decide, begun, go_on, ended = Harness.decide, threading.Event(), threading.Event(), threading.Event()

    def late(self, ep):
        begun.set()
        go_on.wait(10)
        try:
            return decide(self, ep)
        finally:
            ended.set()
    monkeypatch.setattr(Harness, "decide", late)
    run, out = app_run(tmp_path), []
    t = threading.Thread(target=lambda: out.append(run()))
    t.start()
    begun.wait(10)
    run.stopping = True
    t.join(10)
    assert out[0]["status"] == "stopped" and not fake.starts
    go_on.set()
    ended.wait(10)
    assert none_left(fake) and run._client._process is None


def test_a_closed_call_says_so(fake):
    c = make_client(PolicyConfig(CLAUDE_CODE_URL, MODEL))
    fake.steps({"hang": 1})
    threading.Timer(0.5, c.close).start()
    with using(c), pytest.raises(PolicyError, match="closed during the call"):
        c.chat([user(text("hi"))])

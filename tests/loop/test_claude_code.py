"""The Claude Code client (legato/claude_code.py) against a fake `claude`: a small script that logs how it was started
and what it was sent, and answers as a list of steps says. No network and no real Claude Code."""
from __future__ import annotations

import base64
import contextlib
import gc
import json
import os
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import pytest

from legato import claude_code
from legato.claude_code import ClaudeCodeClient, make_client
from legato.config import CLAUDE_CODE_URL, KEYED, PROVIDERS
from legato.loop.harness import Harness
from legato.loop.replies import no_tool_calls
from legato.model import PolicyClient, PolicyConfig, PolicyError, RequestBudget, tiny_png

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the fake claude is a #! script")

FAKE = r'''#!%s
import json, os, sys, time
home = os.environ["FAKE_CLAUDE_HOME"]
def log(**k):
    with open(home + "/log.jsonl", "a") as f:
        f.write(json.dumps(k) + "\n")
def say(e):
    print(json.dumps(e), flush=True)
if "auth" in sys.argv:
    log(auth=sys.argv[1:], env=dict(os.environ), pid=os.getpid())
    if "login" in sys.argv:
        login = json.load(open(home + "/login.json"))
        sys.stdout.write("Opening browser to sign in...\nIf the browser didn't open, visit:\n"
                         "https://claude.ai/oauth/authorize?state=abc\nPaste code here if prompted > ")
        sys.stdout.flush()
        if login.get("hang"):
            time.sleep(60)
        if login.get("then"):
            open(home + "/auth.json", "w").write(json.dumps(login["then"]))
        sys.exit(login.get("exit", 0))
    print(open(home + "/auth.json").read())
    sys.exit(0)
log(start=sys.argv[1:], env=dict(os.environ), cwd=os.getcwd(), pid=os.getpid(),
    system=open(sys.argv[sys.argv.index("--system-prompt-file") + 1]).read())
if os.path.exists(home + "/old"):
    sys.exit("error: unknown option '--strict-mcp-config' SECRET-STDERR")
for line in sys.stdin:
    log(got=json.loads(line)["message"]["content"], pid=os.getpid())
    n = sum('"got"' in x[:8] for x in open(home + "/log.jsonl"))
    steps = json.load(open(home + "/steps.json"))
    step = steps[n - 1] if n <= len(steps) else {}
    if step.get("noise"):
        sys.stdout.write("x" * step["noise"] + "\n")
        sys.stderr.write("y" * step["noise"] + "\n")
    if "die" in step:
        sys.stderr.write("SECRET-STDERR")
        os._exit(3)
    say({"type": "system", "subtype": "init", "tools": [], "mcp_servers": [], "apiKeySource": "none",
         **step.get("init", {})})
    for e in step.get("events", []):
        say(e)
    if "die_later" in step:
        os._exit(3)
    if "hang" in step:
        time.sleep(60)
    time.sleep(step.get("slow", 0))
    say({"type": "result", "subtype": "success", "is_error": False, "stop_reason": "end_turn",
         "result": step.get("reply", "reply %%d" %% n), "total_cost_usd": 0.5,
         "usage": {"input_tokens": 5, "cache_creation_input_tokens": 20, "cache_read_input_tokens": 100,
                   "output_tokens": 7}, **step.get("result", {})})
''' % sys.executable

LOGGED_IN = {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty", "subscriptionType": "max"}
RESETS = int(time.time()) + 7200
RESETS_TEXT = f"{datetime.fromtimestamp(RESETS):%H:%M}"


class Fake:
    def __init__(self, home: Path):
        self.home = home
        self.steps()
        self.auth(**LOGGED_IN)

    def steps(self, *steps: dict) -> None:
        (self.home / "steps.json").write_text(json.dumps(steps))

    def auth(self, **status) -> None:
        (self.home / "auth.json").write_text(json.dumps(status))

    def login(self, **how) -> None:
        (self.home / "login.json").write_text(json.dumps(how))

    def log(self, kind: str) -> list[dict]:
        p = self.home / "log.jsonl"
        return [e for e in map(json.loads, p.read_text().splitlines()) if kind in e] if p.exists() else []

    @property
    def starts(self) -> list[dict]:
        return self.log("start")

    @property
    def got(self) -> list[list]:
        return [e["got"] for e in self.log("got")]


@pytest.fixture(scope="module")
def exe(tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("bin") / "claude"               # one for all: macOS checks a new script's first run
    path.write_text(FAKE)
    path.chmod(0o755)
    return path


@pytest.fixture
def fake(exe, tmp_path, monkeypatch):
    home = tmp_path / "fake"
    home.mkdir()
    monkeypatch.setenv("LEGATO_CLAUDE_PATH", str(exe))
    monkeypatch.setenv("FAKE_CLAUDE_HOME", str(home))
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    monkeypatch.setattr(claude_code, "_extra", {})
    monkeypatch.setattr(claude_code.time, "sleep", lambda s, real=time.sleep: real(min(s, 0.01)))    # no backoff
    return Fake(home)


@pytest.fixture
def client(fake):
    with made() as c:
        yield c


@contextlib.contextmanager
def made(**kw):
    c = make_client(PolicyConfig(CLAUDE_CODE_URL, "claude-sonnet-5-5", **{"timeout_s": 20.0, **kw}))
    try:
        yield c
    finally:
        c.close()


def image(seed: int = 0) -> dict:
    b64 = base64.b64encode(tiny_png(seed)).decode()
    return {"type": "image_url", "image_url": {"url": "data:image/png;base64," + b64}}


def text(s: str) -> dict:
    return {"type": "text", "text": s}


def user(*parts) -> dict:
    return {"role": "user", "content": list(parts)}


def said(s: str) -> dict:
    return {"role": "assistant", "content": s}


SYSTEM = {"role": "system", "content": "SYSTEM PROMPT"}
FIRST = [SYSTEM, user(text("Task: go"), image())]


def words(content: list) -> str:
    return "\n".join(b.get("text", "<image>") for b in content)


def gone(pid: int) -> bool:
    until = time.monotonic() + 5            # by the clock: `fake` cuts every sleep short
    while time.monotonic() < until:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.02)
    return False


def removed(folder: str) -> bool:
    until = time.monotonic() + 5
    while time.monotonic() < until:
        if not os.path.exists(folder):
            return True
        time.sleep(0.02)
    return False


# ------------------------------------------------------------ the record, and how claude is started
def test_make_client_picks_by_address():
    http = make_client(PolicyConfig("http://localhost:1/v1", "m"))
    assert type(http) is PolicyClient
    http.close()
    with made() as c:
        assert isinstance(c, ClaudeCodeClient) and isinstance(c, PolicyClient)


def test_record_has_policy_clients_keys(client, fake):
    fake.steps({"events": [{"type": "assistant", "message": {"content": [{"type": "thinking", "thinking": "hmm"}]}}]})
    rec = client.chat(FIRST, max_tokens=9, temperature=0.3)
    http = PolicyClient(PolicyConfig("http://localhost:1/v1", "m"))
    assert set(rec) == set(http._record({}, 0, 0, 1)) | {"sampling", "cut"}
    http.close()
    assert (rec["content"], rec["tool_calls"]) == ("reply 1", None)
    assert (rec["reasoning"], rec["finish_reason"]) == ("hmm", "stop")
    assert rec["usage"] == {"prompt": 125, "completion": 7, "cached": 100, "cost": None}
    assert rec["sampling"] == {"temperature": None, "top_p": None, "seed": None}
    assert (rec["attempts"], rec["cut"], rec["model"], rec["version"]) == (1, 0, "claude-sonnet-5-5", "v0")
    assert 0 < rec["last_attempt_s"] <= rec["s"]


def test_reply_cut_at_the_token_limit(client, fake):
    fake.steps({"result": {"stop_reason": "max_tokens"}})
    assert client.chat(FIRST)["finish_reason"] == "length"


def test_started_as_a_model_only_without_keys_or_session(client, fake, monkeypatch):
    dropped = ["ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "ANTHROPIC_CUSTOM_HEADERS",
               "CLAUDECODE", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY", "CLAUDE_CODE_SESSION_ID",
               "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR", "LEGATO_API_KEY", "E2B_API_KEY",
               *(PROVIDERS[p].key_env for p in KEYED)]
    for k in dropped + ["CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CONFIG_DIR"]:
        monkeypatch.setenv(k, "kept")
    client.chat(FIRST)
    start, auth = fake.starts[0], fake.log("auth")[0]
    for env in (start["env"], auth["env"]):
        assert not [k for k in dropped if k in env]
        assert env["CLAUDE_CODE_OAUTH_TOKEN"] == env["CLAUDE_CONFIG_DIR"] == "kept"
        assert env["CLAUDE_CODE_DISABLE_ATTACHMENTS"] == "1"       # "@/a/file" in the text reads no file
    assert os.environ["ANTHROPIC_API_KEY"] == "kept"                # a copy: Legato's own environment is as it was
    a = start["start"]
    for flag, value in {"--model": "claude-sonnet-5-5", "--tools": "", "--setting-sources": "",
                        "--input-format": "stream-json"}.items():
        assert a[a.index(flag) + 1] == value
    assert "--strict-mcp-config" in a and "--no-session-persistence" in a and "--bare" not in a
    assert os.path.realpath(start["cwd"]) != os.path.realpath(os.getcwd())
    assert fake.got == [[text("Task: go"), {"type": "image", "source": {
        "type": "base64", "media_type": "image/png", "data": base64.b64encode(tiny_png()).decode()}}]]


def test_the_system_prompt_goes_in_a_file(client, fake):
    """claude.cmd, npm's on Windows, cuts an argument at its first newline."""
    system = "Line one\nLine two \u2318\n" + "x" * 200_000
    client.chat([{"role": "system", "content": system}, FIRST[1]])
    start = fake.starts[0]
    assert start["system"] == system and not [a for a in start["start"] if "\n" in a or len(a) > 1000]


# ------------------------------------------------------------ history: append, or start again
def test_a_new_turn_is_sent_alone(client, fake):
    client.chat(FIRST)
    second = FIRST + [said("reply  1\n"), user(text("result"), image(1))]
    client.chat(second)
    client.chat(second + [said("reply 2"), user(image(2))])
    assert len(fake.starts) == 1 and len(fake.log("auth")) == 1
    assert [words(g) for g in fake.got] == ["Task: go\n<image>", "result\n<image>", "<image>"]     # same reply: no note


def test_model_is_told_what_was_taken_of_its_reply(client, fake):
    client.chat(FIRST)
    client.chat(FIRST + [said("(invalid action: no such key)"), user(image(1))])
    assert words(fake.got[1]) == "(Taken from your last reply: (invalid action: no such key))\n<image>"


def test_a_long_reply_keeps_its_end_where_the_refusal_is(client, fake):
    client.chat(FIRST)
    client.chat(FIRST + [said('{"action": "type"} ' + "word " * 900 + "(invalid action: no zoom_in)"), user(image(1))])
    note = words(fake.got[1])
    assert note.startswith('(Taken from your last reply: {"action": "type"}') and len(note) < 2100
    assert note.endswith("(invalid action: no zoom_in))\n<image>")


@pytest.mark.parametrize("change", ["system", "pinned", "older screenshot", "new task", "same call", "two turns"])
def test_any_other_history_starts_again(client, fake, change):
    client.chat(FIRST)
    more = [said("(no action)"), user(text("result"), image(1))]
    system, first = SYSTEM, FIRST[1]
    if change == "system":
        system = {"role": "system", "content": "OTHER"}
    elif change == "pinned":
        first = user(text("Task: go\n\nR1"), image())
    elif change == "older screenshot":
        first = user(text("Task: go"), text("(older screenshot omitted)"))
    msgs = {"new task": [SYSTEM, user(text("Task: other"), image())], "same call": FIRST,
            "two turns": FIRST + more + more}.get(change, [system, first, *more])
    client.chat(msgs)
    assert len(fake.starts) == 2 and gone(fake.starts[0]["pid"])
    got = words(fake.got[1])
    if change == "older screenshot":
        assert got.splitlines()[1:] == ["--- Turn 1 (user) ---", "Task: go", "(older screenshot omitted)",
                                        "--- Turn 2 (your reply) ---", "(no action)",
                                        "--- Newest turn (user): reply to this ---", "result", "<image>"]
    if change in ("new task", "same call"):                         # one turn: sent as it is
        assert got == f"Task: {'other' if change == 'new task' else 'go'}\n<image>"
    client.chat(msgs + [said("reply 2"), user(image(3))])           # and it goes on from there
    assert len(fake.starts) == 2 and words(fake.got[2]) == "<image>"


def test_caller_changing_its_own_list_is_seen(client, fake):
    msgs = [SYSTEM, user(text("one"))]
    client.chat(msgs)
    msgs[1]["content"][0]["text"] = "changed"
    client.chat(msgs + [said("reply 1"), user(text("two"))])
    assert len(fake.starts) == 2 and "changed" in words(fake.got[1])


def test_text_is_never_a_claude_code_command(client, fake):
    client.chat([{"role": "user", "content": "/compact"}])
    client.chat([user(image(), text(" /help"))])
    assert [words(g) for g in fake.got] == ["Text: /compact", "<image>\nText:  /help"]


def test_empty_text_is_left_out_and_unknown_parts_refused(client, fake):
    client.chat([user(text(""), text("hi"))])
    assert words(fake.got[0]) == "hi"
    with pytest.raises(PolicyError, match="input_audio"):
        client.chat([user({"type": "input_audio"})])
    with pytest.raises(PolicyError, match="base64 data"):
        client.chat([user({"type": "image_url", "image_url": {"url": "https://example.com/a.png"}})])
    with pytest.raises(PolicyError, match="no user message"):
        client.chat([SYSTEM])


# ------------------------------------------------------------ tools
def test_tools_are_refused_before_anything_is_sent(client, fake):
    budget = RequestBudget(1)
    token = client.request_budget.set(budget)
    with pytest.raises(PolicyError) as e:
        client.chat(FIRST, tools=[{"type": "function"}], tool_choice="auto")
    client.request_budget.reset(token)
    assert no_tool_calls(str(e.value)) and budget.remaining == 1 and not fake.log("auth") and not fake.starts


def test_the_loop_falls_back_to_json_and_appends(fake):
    fake.steps({"reply": 'Clicking.\n{"action": "left_click", "coordinate": [10, 10]}'},
               {"reply": '{"action": "done"}'})
    h = Harness(model="claude-sonnet-5-5", base_url="http://localhost:1/v1")
    h.client.close()
    with made() as h.client:
        png = tiny_png(0, 1280, 800)
        ep = h.begin("press it", png)
        plan = h.decide(ep)
        assert [a.type for a in plan.actions] == ["click"] and h.native_tools is False
        h.feed(ep, plan, [png])
        assert h.decide(ep).done
    assert len(fake.starts) == 1 and len(fake.got) == 2
    assert ep.turns[1]["text"].startswith("Clicking.\n") and words(fake.got[1]) == "<image>"    # taken whole: not repeated


# ------------------------------------------------------------ whose account pays
@pytest.mark.parametrize("status, said_", [
    ({"loggedIn": False, "authMethod": "none"}, "not logged in: run claude auth login"),
    ({**LOGGED_IN, "authMethod": "api_key"}, "not using a Claude plan"),
    ({**LOGGED_IN, "apiProvider": "bedrock"}, "bedrock"),
])
def test_login_is_checked_first(client, fake, status, said_):
    fake.auth(**status)
    with pytest.raises(PolicyError, match=said_):
        client.chat(FIRST)
    assert not fake.starts and len(fake.log("auth")) == 1           # not retried
    fake.auth(**LOGGED_IN)
    assert client.chat(FIRST)["content"] == "reply 1"               # logged in since: asked again


def test_login_status_that_is_not_json(client, fake):
    (fake.home / "auth.json").write_text("unknown command")
    with pytest.raises(PolicyError, match="claude update"):
        client.chat(FIRST)


def test_a_setup_token_is_a_plan_login(client, fake):
    fake.auth(loggedIn=True, authMethod="oauth_token", apiProvider="firstParty")
    assert client.chat(FIRST)["content"] == "reply 1"


@pytest.mark.parametrize("init, said_", [
    ({"apiKeySource": "ANTHROPIC_API_KEY"}, r"would bill an API key \(from ANTHROPIC_API_KEY\)"),
    ({"apiKeySource": None}, "would bill"),
    ({"tools": ["Bash"]}, "tools or MCP servers"),
    ({"mcp_servers": [{"name": "x"}]}, "tools or MCP servers"),
])
def test_every_start_of_a_turn_is_checked(client, fake, init, said_):
    fake.steps({}, {"init": init})
    client.chat(FIRST)
    with pytest.raises(PolicyError, match=said_):
        client.chat(FIRST + [said("reply 1"), user(image())])
    assert len(fake.got) == 2 and gone(fake.starts[0]["pid"])


@pytest.mark.parametrize("flags, said_", [
    ({"isUsingOverage": True}, f"extra usage, which is billed.*{RESETS_TEXT}"),
    ({"isUsingOverage": False, "overageInUse": True}, "extra usage, which is billed.*does not cover"),
])
def test_extra_usage_is_refused_by_every_client(fake, monkeypatch, flags, said_):
    info = {"status": "allowed", "resetsAt": RESETS, "rateLimitType": "five_hour", **flags}
    fake.steps({"events": [{"type": "rate_limit_event", "rate_limit_info": info}]})
    for _ in range(2):                                              # each run makes a client of its own
        with made() as c, pytest.raises(PolicyError, match=said_):
            c.chat(FIRST)
    assert len(fake.got) == 1 and gone(fake.starts[0]["pid"])       # the second sent nothing
    other = make_client(PolicyConfig(CLAUDE_CODE_URL, "claude-haiku-5-5", timeout_s=20.0))
    assert other.chat(FIRST)["content"] == "reply 2"                # another model may still be in the plan
    other.close()
    monkeypatch.setattr(claude_code.time, "time", lambda now=time.time(): now + 3700)      # before the reset
    with made() as c:
        assert c.chat(FIRST)["content"] == "reply 3"


# ------------------------------------------------------------ limits and errors
@pytest.mark.parametrize("step, said_", [
    ({"events": [{"type": "rate_limit_event", "rate_limit_info": {
        "status": "rejected", "resetsAt": RESETS, "rateLimitType": "five_hour"}}]},
     f"Claude plan's 5-hour limit was reached.*{RESETS_TEXT}"),
    ({"result": {"is_error": True, "result": "You've hit your session limit · resets 3:45pm (Europe/Paris)"}},
     r"plan's usage limit was reached \(it resets 3:45pm \(Europe/Paris\)\)"),
    ({"result": {"is_error": True, "result": f"Claude AI usage limit reached|{RESETS}"}}, RESETS_TEXT),
])
def test_a_plan_limit_says_when_it_resets(client, fake, step, said_):
    fake.steps(step)
    with pytest.raises(PolicyError, match=said_):
        client.chat(FIRST)
    assert len(fake.got) == 1                                       # not retried


def test_an_allowed_rate_limit_event_is_fine(client, fake):
    fake.steps({"events": [{"type": "rate_limit_event", "rate_limit_info": {
        "status": "allowed_warning", "resetsAt": RESETS, "rateLimitType": "seven_day", "isUsingOverage": False}}]})
    assert client.chat(FIRST)["content"] == "reply 1"


def test_other_errors_are_short_and_not_retried(client, fake):
    fake.steps({"result": {"is_error": True, "result": "API Error: 400 " + "bad " * 500}},
               {"result": {"is_error": True, "result": "Failed to authenticate. API Error: 401 sk-ant-oat01-abc"}},
               {"result": {"subtype": "error_during_execution", "result": None, "errors": ["it broke"]}},
               {"events": [{"type": "assistant", "message": {"model": "<synthetic>", "content": []}}],
                "reply": "n/a here"})
    with pytest.raises(PolicyError, match="Claude Code: API Error: 400") as e:
        client.chat(FIRST)
    assert len(str(e.value)) < 400
    with pytest.raises(PolicyError, match="401.*claude auth login") as e:
        client.chat(FIRST)
    assert "oat01" not in str(e.value)
    with pytest.raises(PolicyError, match="it broke"):
        client.chat(FIRST)
    with pytest.raises(PolicyError, match="n/a here"):              # Claude Code's own words are not the model's
        client.chat(FIRST)
    assert len(fake.got) == 4 and len(fake.log("auth")) == 2        # the login is looked at again after a 401


def test_not_installed_and_not_runnable(client, tmp_path, monkeypatch):
    monkeypatch.setattr(claude_code, "find_claude", lambda: None)
    with pytest.raises(PolicyError, match="not installed.*LEGATO_CLAUDE_PATH"):
        client.chat(FIRST)
    monkeypatch.setattr(claude_code, "find_claude", lambda: str(tmp_path / "missing"))
    with pytest.raises(PolicyError, match="could not start Claude Code"):
        client.chat(FIRST)


def test_a_claude_too_old_for_the_flags(client, fake):
    (fake.home / "old").touch()
    with pytest.raises(PolicyError, match="does not know --strict-mcp-config.*claude update") as e:
        client.chat(FIRST)
    assert "SECRET" not in str(e.value) and len(fake.starts) == 1


# ------------------------------------------------------------ timeouts, retries, budget
def test_timeout_kills_and_retries_with_the_transcript(fake):
    fake.steps({}, {"hang": 1})
    with made(timeout_s=1.5) as c:
        c.chat(FIRST)
        rec = c.chat(FIRST + [said("taken"), user(text("result"), image(1))])
    assert (rec["content"], rec["attempts"], rec["cut"]) == ("reply 3", 2, 1)
    assert rec["retry_reasons"] == ["timeout after 2 s"]
    assert len(fake.starts) == 2 and gone(fake.starts[0]["pid"])
    assert words(fake.got[1]).startswith("(Taken from") and "--- Turn 2 (your reply) ---\ntaken" in words(fake.got[2])


def test_every_attempt_failing(client, fake):
    fake.steps({"die": 1}, {"die_later": 1})
    with pytest.raises(PolicyError, match=r"did not answer \(2 attempts\): it ended without a reply") as e:
        client.chat(FIRST)
    assert "SECRET" not in str(e.value) and e.value.cut == 1        # the first died before it could ask the model
    assert client.chat(FIRST)["content"] == "reply 3"


def test_a_process_that_died_between_calls_is_not_a_failed_attempt(client, fake):
    client.chat(FIRST)
    os.kill(fake.starts[0]["pid"], signal.SIGKILL)
    assert client._process.ended.wait(5)
    rec = client.chat(FIRST + [said("reply 1"), user(image(1))])
    assert rec["attempts"] == 1 and len(fake.starts) == 2 and "Newest turn" in words(fake.got[1])


def test_deadline_caps_the_attempt_and_the_retries(client, fake):
    fake.steps({"hang": 1})
    client.deadline = time.monotonic() + 1.0
    t = time.monotonic()
    with pytest.raises(PolicyError, match=r"time limit ran out \(timeout"):
        client.chat(FIRST)
    assert time.monotonic() - t < 5 and len(fake.got) == 1
    with pytest.raises(PolicyError, match="time limit ran out"):
        client.chat(FIRST)
    assert len(fake.got) == 1


def test_budget_counts_what_is_sent(client, fake):
    fake.steps({}, {"die_later": 1})
    budget = RequestBudget(2)
    token = client.request_budget.set(budget)
    try:
        client.chat(FIRST)
        with pytest.raises(PolicyError, match=r"request limit \(2\)") as e:
            client.chat(FIRST)                                      # it dies, and there is none left for the retry
        assert e.value.cut == 1 and budget.remaining == 0 and budget.refused
        with pytest.raises(PolicyError, match=r"request limit \(2\)"):
            client.chat(FIRST)
    finally:
        client.request_budget.reset(token)
    assert len(fake.got) == 2


def test_semaphore_is_held_for_each_attempt_and_given_back(fake):
    held = []

    class Sem:
        def acquire(self, timeout=None):
            held.append("+")
            return True

        def release(self):
            held.append("-")
    fake.steps({"die": 1}, {}, {"result": {"is_error": True}})
    c = make_client(PolicyConfig(CLAUDE_CODE_URL, "m", timeout_s=20), semaphore=Sem())
    c.chat(FIRST)
    with pytest.raises(PolicyError):
        c.chat(FIRST)
    c.close()
    assert held == ["+", "-"] * 3


def test_large_images_and_a_talkative_claude_do_not_deadlock(client, fake):
    fake.steps({"noise": 1_000_000}, {"noise": 1_000_000})
    big = {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + "A" * 8_000_000}}
    client.chat([user(big)])
    client.chat([user(big), said("reply 1"), user(big)])
    assert [len(g[-1]["source"]["data"]) for g in fake.got] == [8_000_000] * 2 and len(fake.starts) == 1


def test_a_claude_that_stops_reading_still_times_out(tmp_path, monkeypatch, fake):
    exe = tmp_path / "deaf"
    exe.write_text(f"#!{sys.executable}\nimport sys, time\n"
                   f"if 'auth' in sys.argv: print({json.dumps(LOGGED_IN)!r}); sys.exit()\ntime.sleep(60)\n")
    exe.chmod(0o755)
    monkeypatch.setenv("LEGATO_CLAUDE_PATH", str(exe))
    big = {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + "A" * 2_000_000}}
    t = time.monotonic()
    with made(timeout_s=1.0, retries=0) as c, pytest.raises(PolicyError, match="timeout after 1 s"):
        c.chat([user(big)])
    assert time.monotonic() - t < 8


def test_calls_from_two_threads_run_one_at_a_time(client, fake):
    fake.steps({"slow": 0.3})
    out = []
    threads = [threading.Thread(target=lambda: out.append(client.chat(FIRST)["content"])) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert out == ["reply 1", "reply 2"] and len(fake.got) == 2     # the same call twice is asked twice


# ------------------------------------------------------------ nothing left behind
def test_close_and_reopen(client, fake):
    client.chat(FIRST)
    start = fake.starts[0]
    client.close()
    client.close()
    assert gone(start["pid"]) and removed(start["cwd"])
    client.chat(FIRST + [said("reply 1"), user(image(1))])
    assert len(fake.starts) == 2 and "Newest turn" in words(fake.got[1])


def test_close_during_a_call_ends_it(client, fake):
    fake.steps({"hang": 1})
    err = []

    def call():
        try:
            client.chat(FIRST)
        except PolicyError as e:
            err.append(str(e))
    t = threading.Thread(target=call)
    t.start()
    while not fake.got:
        time.sleep(0.01)
    client.close()
    t.join(10)
    assert err == ["the model client was closed during the call"] and len(fake.starts) == 1


def test_garbage_collection_ends_the_process(fake):
    c = make_client(PolicyConfig(CLAUDE_CODE_URL, "m"))
    c.chat(FIRST)
    start = fake.starts[0]
    del c
    gc.collect()
    assert gone(start["pid"]) and removed(start["cwd"])


def test_interpreter_exit_ends_the_process(fake):
    code = ("from legato.claude_code import make_client; from legato.model import PolicyConfig\n"
            f"c = make_client(PolicyConfig({CLAUDE_CODE_URL!r}, 'm'))\n"
            "print(c.chat([{'role': 'user', 'content': 'hi'}])['content'])")
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert (r.stdout.strip(), r.stderr) == ("reply 1", "")
    start = fake.starts[0]
    assert gone(start["pid"]) and removed(start["cwd"])


# ------------------------------------------------------------------ signing in from an app
OUT = {"loggedIn": False, "authMethod": "none", "apiProvider": "firstParty"}


@pytest.mark.parametrize("auth, state, plan", [
    (LOGGED_IN, "signed_in", "max"), (OUT, "signed_out", ""),
    ({"loggedIn": True, "authMethod": "console", "apiProvider": "firstParty"}, "signed_out", ""),
    ({"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "bedrock"}, "signed_out", "")])
def test_login_status_counts_only_a_claude_plan(fake, auth, state, plan):
    fake.auth(**auth)
    now = claude_code.login_status()
    assert (now["state"], now["plan"]) == (state, plan)
    assert ("bills each call" in now["error"]) == (auth["loggedIn"] and state == "signed_out")


def test_login_status_without_claude(monkeypatch, tmp_path):
    monkeypatch.setenv("LEGATO_CLAUDE_PATH", str(tmp_path / "none"))
    assert claude_code.login_status()["state"] == "missing"
    assert claude_code.sign_in(threading.Event(), lambda url: None)["state"] == "missing"


def test_sign_in_gives_the_page_and_ends_signed_in(fake, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-secret")
    fake.auth(**OUT)
    fake.login(then=LOGGED_IN)
    urls = []
    assert claude_code.sign_in(threading.Event(), urls.append) == {"state": "signed_in", "plan": "max", "error": ""}
    assert urls == ["https://claude.ai/oauth/authorize?state=abc"]
    login = next(e for e in fake.log("auth") if "login" in e["auth"])
    assert login["auth"] == ["auth", "login"] and "ANTHROPIC_API_KEY" not in login["env"]


@pytest.mark.parametrize("how, cancelled, timeout, error", [
    ({"exit": 1}, False, 20, "did not finish"), ({"hang": True}, True, 20, ""), ({"hang": True}, False, 1.0, "too long")])
def test_a_sign_in_that_does_not_finish_leaves_nothing_running(fake, how, cancelled, timeout, error):
    fake.auth(**OUT)
    fake.login(**how)
    cancel = threading.Event()
    now = claude_code.sign_in(cancel, lambda url: cancel.set() if cancelled else None, timeout)
    assert now["state"] == "signed_out" and error in now["error"] and bool(error) == bool(now["error"])
    pid = next(e["pid"] for e in fake.log("auth") if "login" in e["auth"])
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_a_sign_in_started_as_python_exits_leaves_nothing_running(fake, monkeypatch):
    fake.auth(**OUT)
    fake.login(hang=True)
    started = []
    real = claude_code.subprocess.Popen
    monkeypatch.setattr(claude_code.subprocess, "Popen", lambda *a, **k: started.append(real(*a, **k)) or started[-1])

    def no_threads(self):
        raise RuntimeError("can't create new thread at interpreter shutdown")
    monkeypatch.setattr(threading.Thread, "start", no_threads)
    assert claude_code.sign_in(threading.Event(), lambda url: None)["state"] == "signed_out"
    assert started[0].returncode is not None

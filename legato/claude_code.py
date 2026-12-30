"""The model call through Claude Code: the installed `claude` command, logged in to the person's Claude plan, in place
of an API. It is only the model here. It gets no tools, no MCP servers and no settings files; Legato's loop, safety
checks and tools stay in charge.

`ClaudeCodeClient` is a `PolicyClient` whose `chat` talks to one `claude` process over stream-json instead of HTTP:
- The loop sends its whole history at every call and `claude` only takes the next message, so a call that adds one
  reply and one user turn sends that turn alone. Any other change (an old screenshot dropped, a new task) starts a
  fresh process with the history as one transcript.
- It never bills an API key: the process gets an environment without one, and a reply is taken only after `claude`
  reports that it uses none. Usage past the plan's limits is billed, so that stops the call too.
- `claude` takes no temperature, top_p, seed or max_tokens: they are not sent, and the record's `sampling` says so.
"""
from __future__ import annotations

import collections
import contextlib
import hashlib
import json
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import weakref
from datetime import datetime
from typing import Any, Callable, Iterator

from legato.config import find_claude, is_claude_code
from legato.model import PolicyClient, PolicyConfig, PolicyError, RequestBudget, _failed

NOT_INSTALLED = ("Claude Code is not installed, or its `claude` command was not found. Install it "
                 "(https://claude.com/claude-code) and run claude auth login, or set LEGATO_CLAUDE_PATH to it")
LOGIN = ("run claude auth login and choose your Claude account (with no browser here: run claude setup-token where "
         "there is one, and set CLAUDE_CODE_OAUTH_TOKEN)")
# Worded so that legato.loop.replies.no_tool_calls reads it, and the loop asks for JSON replies instead
NO_TOOL_CALLS = "Claude Code does not support tool calls from Legato: ask for the actions as JSON in the reply"
NO_SYSTEM = "Answer the user's message."         # an empty system prompt would get Claude Code's own, a coding agent's

# What the process does not inherit: keys, other servers and clouds, and the state of a Claude Code session Legato may
# itself be running in. The login (CLAUDE_CODE_OAUTH_TOKEN, CLAUDE_CONFIG_DIR) and what a network needs are kept.
_DROP = ("ANTHROPIC_", "CLAUDE_CODE_", "CLAUDE_AGENT_SDK_")
_DROP_NAMES = {"CLAUDECODE", "CLAUDE_EFFORT", "CLAUDE_PID"}
_DROP_ENDS = "_API_KEY"                         # LEGATO_API_KEY and every provider's: not Claude Code's to see
_KEEP = {"CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_GIT_BASH_PATH", "CLAUDE_CODE_CERT_STORE", "CLAUDE_CODE_CLIENT_CERT",
         "CLAUDE_CODE_CLIENT_KEY", "CLAUDE_CODE_CLIENT_KEY_PASSPHRASE"}

_PLAN_LIMIT = re.compile(r"\b(hit|reached) your\b.*\b(limit|budget)\b|\bout of (extra )?usage\b|"
                         r"\b(usage|session|weekly|5-hour|opus|sonnet) limit (was )?reached\b", re.I)
_LIMIT_NAMES = {"five_hour": "5-hour limit", "seven_day": "weekly limit", "seven_day_opus": "weekly Opus limit",
                "seven_day_sonnet": "weekly Sonnet limit"}
# The models billed as extra usage when last asked: until when they are not asked again, and the error to raise. For
# every client of this process, as each run makes its own.
_extra: dict[str, tuple[float, str]] = {}
_EXTRA_S = 3600.0                               # at most: the person may have changed their plan or login since
_FINISH = {"max_tokens": "length", "model_context_window_exceeded": "length", "refusal": "content_filter"}


def make_client(cfg: PolicyConfig, semaphore: Any = None) -> PolicyClient:
    """The model client for cfg.base_url: Claude Code for config.CLAUDE_CODE_URL, else HTTP."""
    return (ClaudeCodeClient if is_claude_code(cfg.base_url) else PolicyClient)(cfg, semaphore)


@contextlib.contextmanager
def using(*clients: Any) -> Iterator[None]:
    """One use of the clients, such as a run or a model check. When it ends, however it ends, a Claude Code client's
    process does too, unless another use of that client is still on. An HTTP client is left as it is, with its
    connections, for the next use."""
    mine = [c for c in clients if isinstance(c, ClaudeCodeClient)]
    for c in mine:
        c._enter()
    try:
        yield
    finally:
        for c in mine:
            c._leave()


class _Lost(Exception):
    """An attempt that ended without a reply and is worth another. `sent`: the plan may still be charged for it."""

    def __init__(self, message: str, sent: bool):
        super().__init__(message)
        self.sent = sent


def _environment(path: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items()
           if k in _KEEP or not (k.startswith(_DROP) or k.endswith(_DROP_ENDS) or k in _DROP_NAMES)}
    # Without this, "@/some/file" anywhere in the text (a web page's, say) puts that file into the prompt, tools or not.
    env["CLAUDE_CODE_DISABLE_ATTACHMENTS"] = "1"
    # an app started from the Dock has a short PATH, and an npm-installed claude needs the node beside it
    env["PATH"] = os.pathsep.join(p for p in (os.path.dirname(os.path.abspath(path)), env.get("PATH", "")) if p)
    return env


def _stop(proc: subprocess.Popen, folder: str, owner: int) -> None:
    """End the process and all it started, and remove its folder, without holding the caller up: `claude` takes about a
    second to exit. Does nothing in a forked copy of this process."""
    if os.getpid() != owner:
        return
    if threading.main_thread().is_alive():
        try:
            threading.Thread(target=_end, args=(proc, folder)).start()      # not a daemon: Python waits for it at exit
            return
        except RuntimeError:                           # no new threads: Python is on its way out
            pass
    _end(proc, folder)


def _end(proc: subprocess.Popen, folder: str) -> None:
    try:
        if proc.returncode is None and sys.platform == "win32":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, timeout=10)
            proc.kill()
        elif proc.returncode is None:
            for sig, wait in ((signal.SIGTERM, 3.0), (signal.SIGKILL, 5.0)):    # time to finish saving a login
                try:
                    os.killpg(proc.pid, sig)
                except OSError:                        # already gone
                    pass
                try:
                    proc.wait(wait)
                except subprocess.TimeoutExpired:
                    pass
        try:
            proc.stdin.close()
        except (OSError, ValueError):
            pass
        proc.wait(5)
    except (OSError, subprocess.SubprocessError):
        pass
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def _read_events(stdout: Any, events: queue.Queue, ended: threading.Event) -> None:
    with stdout:
        for line in stdout:
            events.put(line)
    ended.set()
    events.put(None)


def _read_errors(stderr: Any, tail: collections.deque) -> None:
    with stderr:
        tail.extend(stderr)


def _write(stdin: Any, data: bytes) -> None:
    try:
        stdin.write(data)
        stdin.flush()
    except (OSError, ValueError):                      # it ended: the reader sees that
        pass


class _Process:
    """One running `claude`, in a folder of its own. The pipes have a thread each, so a large screenshot going
    in never waits on what is coming out, and a stuck process never holds the caller past its timeout."""

    def __init__(self, path: str, model: str, system: str, owner: object):
        folder = tempfile.mkdtemp(prefix="legato-claude-")
        prompt = os.path.join(folder, "system.txt")    # a file: npm's claude.cmd on Windows cuts an argument at a newline
        args = [path, "-p", "--model", model, "--input-format", "stream-json", "--output-format", "stream-json",
                "--verbose", "--tools", "", "--strict-mcp-config", "--setting-sources", "", "--no-session-persistence",
                "--system-prompt-file", prompt]
        try:
            with open(prompt, "w", encoding="utf-8", newline="") as f:
                f.write(system or NO_SYSTEM)
            self.proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                         cwd=folder, env=_environment(path), start_new_session=True,
                                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError as e:
            shutil.rmtree(folder, ignore_errors=True)
            raise PolicyError(f"could not start Claude Code: {e.strerror or type(e).__name__}") from None
        # also run when `owner` is garbage collected and at interpreter exit
        self.stop = weakref.finalize(owner, _stop, self.proc, folder, os.getpid())
        self.events: queue.Queue = queue.Queue()
        self.ended = threading.Event()
        self._errors: collections.deque = collections.deque(maxlen=20)
        threading.Thread(target=_read_events, args=(self.proc.stdout, self.events, self.ended), daemon=True).start()
        self._err = threading.Thread(target=_read_errors, args=(self.proc.stderr, self._errors), daemon=True)
        self._err.start()

    def send(self, content: list) -> None:
        line = json.dumps({"type": "user", "message": {"role": "user", "content": content}}).encode() + b"\n"
        threading.Thread(target=_write, args=(self.proc.stdin, line), daemon=True).start()

    def unknown_option(self) -> str:
        """The option this `claude` is too old to know, if that is why it ended. The rest of stderr is never shown."""
        self._err.join(1.0)
        m = re.search(rb"unknown option '?(--[\w-]+)", b"".join(self._errors))
        return m.group(1).decode() if m else ""


class ClaudeCodeClient(PolicyClient):
    """PolicyClient's calls, records, retries and limits, answered by the installed Claude Code on its Claude plan.
    One call runs at a time. close() ends the process; a later chat() starts another."""

    def __init__(self, cfg: PolicyConfig, semaphore: Any = None):
        super().__init__(cfg, semaphore)
        self._one = threading.Lock()                   # one call at a time
        self._state = threading.RLock()                # the next three, which close() and using() change from any thread
        self._process: _Process | None = None
        self._closes = 0
        self._uses = 0                                 # the using() blocks it is in
        self._sent: list[bytes] = []                   # a digest of each message the process has been given
        self._reply = ""                               # what it last answered, word for word
        self._logged_in = False

    def chat(self, messages: list, max_tokens: int | None = None, temperature: float | None = None,
             top_p: float | None = None, tools: list | None = None, tool_choice=None, extra: dict | None = None) -> dict:
        """One policy step, as PolicyClient.chat: the same record, retries, deadline, budget and errors. `claude` has
        no setting for max_tokens, temperature, top_p and `extra`, so they do nothing. Tools are refused before
        anything is sent. usage's cost is None: the plan is not billed per call."""
        if tools:
            raise PolicyError(NO_TOOL_CALLS)
        budget = self.request_budget.get()
        if budget is not None:
            budget.check()
        t0 = time.perf_counter()
        if not self._one.acquire(timeout=-1 if self.deadline is None else max(0.0, self.deadline - time.monotonic())):
            raise _failed("the run's time limit ran out", 0)
        try:
            return self._chat(messages, t0, budget)
        finally:
            self._one.release()

    def _chat(self, messages: list, t0: float, budget: RequestBudget | None) -> dict:
        until, said = _extra.get(self.cfg.model, (0.0, ""))
        if time.time() < until:
            raise PolicyError(said)
        digests = [_digest(m) for m in messages]
        last, why = "", []
        attempt = failures = cut = 0
        closes = self._closes
        while True:
            left = float("inf") if self.deadline is None else max(0.0, self.deadline - time.monotonic())
            acquired = (self.sem.acquire(timeout=min(left, max(600.0, 10 * self.cfg.timeout_s)))
                        if self.sem is not None else False)
            try:
                limit = self._limit()
                if self.deadline is not None and limit <= 0:
                    raise _failed("the run's time limit ran out" + (f" ({last})" if last else ""), cut)
                attempt += 1
                ta = time.perf_counter()
                reply = self._attempt(messages, digests, limit, budget, cut, closes)
                rec = self._record(reply, time.perf_counter() - t0, time.perf_counter() - ta, attempt)
                rec["sampling"] = {"temperature": None, "top_p": None, "seed": None}
                if why:
                    rec["retry_reasons"] = why
                rec["cut"] = cut
                return rec
            except _Lost as e:
                last = str(e)
                cut += e.sent
            except PolicyError as e:
                e.cut = max(e.cut, cut)
                raise
            finally:
                if acquired:
                    self.sem.release()
            if self._closes != closes:
                raise _failed("the model client was closed during the call", cut)
            why.append(last)
            failures += 1
            if failures > self.cfg.retries:
                break
            if budget is not None:
                budget.check(cut)                      # no backoff when no retry can be sent
            time.sleep(min(2.0, 0.5 * failures, max(0.0, self._limit())))
        raise _failed(f"Claude Code did not answer ({attempt} attempt{'' if attempt == 1 else 's'}): {last}", cut)

    def _attempt(self, messages: list, digests: list[bytes], limit: float, budget: RequestBudget | None, cut: int,
                 closes: int) -> dict:
        """Send the call to the process, or to a new one, and return the reply in the shape of an API's."""
        until = time.perf_counter() + limit
        p, known = self._process, len(self._sent)
        if (p is not None and not p.ended.is_set() and digests[:known] == self._sent
                and [m.get("role") for m in messages[known:]] == ["assistant", "user"]):
            content = _blocks(messages[-1])
            taken = _plain(messages[-2])
            if " ".join(taken.split()) != " ".join(self._reply.split()):
                if len(taken) > 2000:                  # the end says what was not taken, and why
                    taken = f"{taken[:1000]} ... {taken[-1000:]}"
                content.insert(0, _text(f"(Taken from your last reply: {taken})"))
        else:
            content = _history(messages)
            p = self._open("\n\n".join(_plain(m) for m in messages if m.get("role") == "system"), until, closes)
        try:
            if budget is not None:
                budget.reserve(cut)
            p.send(content)
            reply = self._answer(p, until, limit, cut)
        except BaseException:                          # a process left mid-answer would answer the next call with it
            self._drop()
            raise
        self._sent, self._reply = digests, reply["choices"][0]["message"]["content"]
        return reply

    def _open(self, system: str, until: float, closes: int) -> _Process:
        self._drop()
        path = find_claude()
        if not path:
            raise PolicyError(NOT_INSTALLED)
        if not self._logged_in:
            _check_login(path, until - time.perf_counter())
            self._logged_in = True
        p = _Process(path, self.cfg.model, system, self)
        with self._state:
            if self._closes == closes:
                self._process = p
                return p
        p.stop()
        raise _Lost("closed", False)

    def _answer(self, p: _Process, until: float, limit: float, cut: int) -> dict:
        """Read one turn's events up to its result. Raises _Lost when there is none in time, PolicyError when the
        turn must not go on (a key in use, a limit reached) or failed."""
        checked = synthetic = False
        thinking: list[str] = []
        plan: dict = {}
        while True:
            left = until - time.perf_counter()
            try:
                line = p.events.get(timeout=left) if left > 0 else b""
            except queue.Empty:
                line = b""
            if line == b"":
                raise _Lost(f"timeout after {limit:.0f} s", True)
            if line is None:
                option = p.unknown_option()
                if option:
                    raise _failed(f"this Claude Code is too old for Legato (it does not know {option}): run claude "
                                  "update", cut)
                raise _Lost("it ended without a reply", checked)
            try:
                e = json.loads(line)
            except ValueError:
                continue
            kind = e.get("type") if isinstance(e, dict) else None
            if kind == "system" and e.get("subtype") == "init":
                wrong = _not_only_the_model(e)
                if wrong:
                    raise _failed(f"stopped Claude Code: {wrong}", cut + 1)
                checked = True
            elif kind == "rate_limit_event":
                plan = e.get("rate_limit_info") or {}
                if plan.get("isUsingOverage") or plan.get("overageInUse"):
                    if plan.get("isUsingOverage"):
                        said = ("the Claude plan's limit was reached and Claude Code has moved to extra usage, which is "
                                f"billed, so Legato stopped{_resets(plan)}. Wait for it, or choose another model")
                    else:                              # within the plan's limits: a model or a call it does not cover
                        said = ("Claude Code used extra usage, which is billed, as the Claude plan does not cover this "
                                "call, so Legato stopped. Choose another model")
                    resets = plan.get("resetsAt")
                    until = time.time() + _EXTRA_S
                    _extra[self.cfg.model] = (min(resets, until) if isinstance(resets, (int, float)) else until, said)
                    raise _failed(said, cut + 1)
                if plan.get("status") == "rejected":
                    raise _failed(_limit_reached(plan), cut)
            elif kind == "assistant" and isinstance(e.get("message"), dict):
                synthetic = e["message"].get("model") == "<synthetic>"        # said by Claude Code, not the model
                thinking += [b["thinking"] for b in e["message"].get("content") or []
                             if isinstance(b, dict) and b.get("type") == "thinking" and b.get("thinking")]
            elif kind == "result":
                text = e["result"] if isinstance(e.get("result"), str) else ""
                if e.get("is_error") or synthetic or str(e.get("subtype") or "").startswith("error"):
                    raise _failed(self._refusal(text or "; ".join(map(str, e.get("errors") or [])), plan), cut)
                if not checked:
                    raise _failed("Claude Code did not say which login it used: run claude update", cut)
                return _as_api(text, "\n".join(thinking), e)

    def _refusal(self, text: str, plan: dict) -> str:
        """A failed turn's error in one short line, with the fix when it is known."""
        text = re.sub(r"sk-ant-[\w-]+", "sk-ant-...", " ".join(text.split()))
        if _PLAN_LIMIT.search(text):
            return _limit_reached(plan, text)
        out = f"Claude Code: {text[:300] or 'the call failed and it gave no reason'}"
        if re.search(r"\b401\b|authenticat|/login|log ?in\b", text, re.I):
            self._logged_in = False                    # ask again at the next call
            out += (". The token in CLAUDE_CODE_OAUTH_TOKEN was refused: make a new one with claude setup-token"
                    if os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") else f". Fix: {LOGIN}")
        return out

    def _drop(self) -> None:
        with self._state:
            p, self._process, self._sent = self._process, None, []
        if p is not None:
            p.stop()

    def _enter(self) -> None:
        with self._state:
            self._uses += 1

    def _leave(self) -> None:
        with self._state:
            self._uses -= 1
            if not self._uses:
                self.close()

    def close(self) -> None:
        """End the process and remove its folder. A call in flight fails; a later one starts a new process."""
        with self._state:
            self._closes += 1
        self._drop()
        super().close()


def _auth_status(path: str, timeout: float) -> tuple[Any, Any, Any, Any]:
    """(logged in, login method, provider, plan) as `claude auth status` gives them; no model is called."""
    with tempfile.TemporaryDirectory(prefix="legato-claude-") as folder:
        try:
            r = subprocess.run([path, "--setting-sources", "", "auth", "status"], cwd=folder, env=_environment(path),
                               stdin=subprocess.DEVNULL, capture_output=True, timeout=max(0.1, timeout),
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired:
            raise _Lost("claude auth status did not answer in time", False) from None
        except OSError as e:
            raise PolicyError(f"could not start Claude Code: {e.strerror or type(e).__name__}") from None
    try:
        said = json.loads(r.stdout)
        return said.get("loggedIn"), said.get("authMethod"), said.get("apiProvider"), said.get("subscriptionType")
    except (ValueError, AttributeError):
        raise PolicyError("could not read claude auth status: run claude update") from None


def _on_a_plan(method: Any, provider: Any) -> bool:
    # "oauth_token": CLAUDE_CODE_OAUTH_TOKEN, which claude setup-token makes for a Claude plan
    return method in ("claude.ai", "oauth_token") and provider in (None, "firstParty")


def _check_login(path: str, timeout: float) -> None:
    """PolicyError with the fix unless `claude` is logged in to a claude.ai account."""
    logged_in, method, provider, _ = _auth_status(path, timeout)
    if not logged_in:
        raise PolicyError(f"Claude Code is not logged in: {LOGIN}")
    if not _on_a_plan(method, provider):
        raise PolicyError(f"Claude Code is not using a Claude plan (its login is {str(method)[:40]}, "
                          f"{str(provider)[:40]}), so its calls would be billed: {LOGIN}")


def login_status(timeout_s: float = 10.0) -> dict:
    """The login as an app shows it: {"state": "missing" (no `claude` command) | "signed_out" | "signed_in" | "error",
    "plan": "max", "pro", ... or "", "error": what is wrong, in words for a person with no terminal, or ""}."""
    path = find_claude()
    if not path:
        return {"state": "missing", "plan": "", "error": ""}
    try:
        logged_in, method, provider, plan = _auth_status(path, timeout_s)
    except (PolicyError, _Lost) as e:
        return {"state": "error", "plan": "", "error": str(e)}
    if logged_in and _on_a_plan(method, provider):
        return {"state": "signed_in", "plan": str(plan or ""), "error": ""}
    return {"state": "signed_out", "plan": "",
            "error": "Claude Code is signed in to an account that bills each call, not to a Claude plan." if logged_in
            else ""}


def sign_in(cancel: threading.Event, on_url: Callable[[str], None], timeout_s: float = 600.0) -> dict:
    """Claude Code's own sign-in (`claude auth login`): it opens the browser and ends by itself once the person has
    finished there. Legato sees neither the password nor the token. on_url gets the page's address, for when no browser
    opened. Returns `login_status` afterwards, with an error when the sign-in did not finish; cancel ends it."""
    path = find_claude()
    if not path:
        return login_status()
    folder = tempfile.mkdtemp(prefix="legato-claude-")
    try:
        proc = subprocess.Popen([path, "auth", "login"], cwd=folder, env=_environment(path),
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                start_new_session=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except OSError as e:
        shutil.rmtree(folder, ignore_errors=True)
        return {"state": "error", "plan": "", "error": f"could not start Claude Code: {e.strerror or type(e).__name__}"}

    def read() -> None:
        with proc.stdout as out:
            for line in out:
                m = re.search(rb"https://[^\s\x1b\x07]+", line)
                if m:
                    on_url(m.group().decode("ascii", "ignore"))

    until, why = time.monotonic() + timeout_s, ""
    try:
        threading.Thread(target=read, daemon=True).start()
        while proc.poll() is None:
            if cancel.wait(0.1):
                break
            if time.monotonic() > until:
                why = "The sign-in took too long. Try again."
                break
        else:
            why = "" if proc.returncode == 0 else "The sign-in did not finish. Try again."
    except RuntimeError:                               # no new threads: Python is on its way out
        pass
    finally:
        _end(proc, folder)
    now = login_status()
    return now if now["state"] != "signed_out" else {**now, "error": now["error"] or why}


def _not_only_the_model(init: dict) -> str:
    """What a turn's init event shows that Legato does not allow, or ""."""
    if init.get("apiKeySource") != "none":
        return (f"it would bill an API key (from {str(init.get('apiKeySource'))[:60]}), not the Claude plan. Remove "
                "that key from Claude Code's settings")
    if init.get("tools") != [] or init.get("mcp_servers") != []:
        return "it started with tools or MCP servers of its own, which would act outside Legato's safety checks"
    return ""


def _resets(plan: dict) -> str:
    """" (it resets Tue 30 Dec at 15:45)" in local time, or "" when the reset time is not known."""
    try:
        at = datetime.fromtimestamp(plan["resetsAt"])
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return ""
    return f" (it resets {at:%a} {at.day} {at:%b} at {at:%H:%M})"


def _limit_reached(plan: dict, text: str = "") -> str:
    name = _LIMIT_NAMES.get(str(plan.get("rateLimitType")), "usage limit")
    when = _resets(plan)
    if not when:                                       # only in Claude Code's own words, which are in local time too
        stamp, said = re.search(r"\|(\d{10})\b", text), re.search(r"\bresets?\s+(?:at\s+)?([^|·]{2,60})", text)
        if stamp:
            when = _resets({"resetsAt": int(stamp.group(1))})
        elif said:
            when = f" (it resets {said.group(1).strip()})"
    return f"the Claude plan's {name} was reached{when}. Wait for it, or choose another model"


def _as_api(text: str, thinking: str, result: dict) -> dict:
    """A turn's result in the shape of an OpenAI-compatible reply, for PolicyClient._record."""
    u = result.get("usage") or {}
    prompt = [u.get(k) for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")]
    return {"choices": [{"message": {"content": text, "reasoning": thinking},
                         "finish_reason": _FINISH.get(str(result.get("stop_reason")), "stop")}],
            "usage": {"prompt_tokens": sum(n or 0 for n in prompt) if any(n is not None for n in prompt) else None,
                      "completion_tokens": u.get("output_tokens"),
                      "prompt_tokens_details": {"cached_tokens": u.get("cache_read_input_tokens")}}}


# ------------------------------------------------------------ the loop's messages as Claude Code takes them
def _digest(message: dict) -> bytes:
    return hashlib.sha256(json.dumps(message, sort_keys=True, default=str).encode()).digest()


def _plain(message: dict) -> str:
    """A message's text, with the tool calls it made as JSON."""
    content = message.get("content") or ""
    parts = [content] if isinstance(content, str) else [c.get("text") or "" for c in content if isinstance(c, dict)]
    if message.get("tool_calls"):
        parts.append(json.dumps(message["tool_calls"]))
    return "\n".join(p for p in parts if p)


def _text(text: str) -> dict:
    # Claude Code runs a text that starts with "/" as one of its own commands (/compact), whoever wrote it
    return {"type": "text", "text": f"Text: {text}" if text.lstrip().startswith("/") else text}


def _blocks(message: dict) -> list:
    """A message's content as Anthropic content blocks, in order."""
    content = message.get("content") or ""
    if isinstance(content, str) or message.get("tool_calls"):
        content = [{"type": "text", "text": _plain(message)}]
    out = []
    for part in content:
        if part.get("type") == "image_url":
            head, _, data = str((part.get("image_url") or {}).get("url") or "").partition(",")
            m = re.fullmatch(r"data:(image/[\w.+-]+);base64", head)
            if not m:
                raise PolicyError("Claude Code takes images as base64 data: URLs only")
            out.append({"type": "image", "source": {"type": "base64", "media_type": m.group(1), "data": data}})
        elif part.get("type") == "text":
            if (part.get("text") or "").strip():       # an empty text block is refused
                out.append(_text(part["text"]))
        else:
            raise PolicyError(f"Claude Code can't be sent a {str(part.get('type'))[:40]!r} part: use text or image_url")
    return out


def _history(messages: list) -> list:
    """The whole conversation as one user message: its only turn as it is, else a transcript, the newest turn last."""
    turns = [m for m in messages if m.get("role") != "system"]
    if not turns:
        raise PolicyError("there is no user message to answer")
    if len(turns) == 1:
        return _blocks(turns[0])
    out = [_text("This is our conversation so far, oldest turn first, with your own replies as they were taken. Reply "
                 "to the newest turn, at the end.")]
    for i, m in enumerate(turns, 1):
        who = "your reply" if m.get("role") == "assistant" else str(m.get("role") or "user")
        name = f"Turn {i} ({who})" if i < len(turns) else f"Newest turn ({who}): reply to this"
        out.append(_text(f"--- {name} ---"))
        out += _blocks(m)
    return out

"""`legato setup`: choose your model and where Legato works, add it to your coding agents, and watch a first task.

    legato setup                       # asks a few questions (about two minutes), then offers a first task
    legato setup --yes                 # no questions: keys already in the environment and the defaults
    legato setup --yes --provider anthropic --api-key - < key.txt --desktop screen --mcp claude,codex
    legato setup --provider claude-code    # your own Claude Code login: no key
    legato setup --json                # what is set up, as one JSON object (for coding agents)
    legato setup --cloud               # save an E2B key for cloud desktops

What it saves (~/.config/legato/config.json, see legato/config.py) is what `legato run`, `legato mcp` and
`legato.run()` use. Run it again any time to change it.
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable

from legato import agent, providers, safety
from legato.loop import check
from legato.cli import doctor
from legato import config as C
from legato._version import __version__

DOCS = "https://legato.computer/docs"
E2B_KEYS = "https://e2b.dev/dashboard"
FIRST_TASK = "On Wikipedia, look up the Eiffel Tower and tell me how tall it is"
CLIENTS = ("claude", "codex", "opencode", "cursor", "claude-desktop")


# ------------------------------------------------------------ asking
_nobody = False   # a question met the end of input (a closed or empty stdin): no more are asked


def _input(prompt: str, secret: bool = False) -> str:
    """One answer, or "" (the question's default) when nobody is there to give one: the rest goes as --yes does."""
    global _nobody
    if _nobody:
        return ""
    try:
        return (getpass.getpass if secret else input)(prompt)
    except EOFError:
        _nobody = True
        print("\n(no answer: taking the defaults from here on, as --yes does)")
        return ""


def _ask(prompt: str, choices: list[str], default: str, describe=lambda c: "") -> str:
    print(prompt)
    for i, c in enumerate(choices, 1):
        print(f"  {i}. {c}" + (f": {describe(c)}" if describe(c) else "") + ("  (default)" if c == default else ""))
    while True:
        got = _input(f"[{choices.index(default) + 1}] ").strip()
        if not got:
            return default
        if got.isdigit() and 1 <= int(got) <= len(choices):
            return choices[int(got) - 1]
        if got in choices:
            return got
        print(f"  type 1 to {len(choices)}")


def _text(prompt: str, default: str = "") -> str:
    got = _input(f"{prompt}" + (f" [{default}]" if default else "") + ": ").strip()
    return got or default


def _yes(prompt: str, default: bool = True) -> bool:
    got = _input(f"{prompt} [{'Y/n' if default else 'y/N'}] ").strip().lower()
    return default if not got else got.startswith("y")


# ------------------------------------------------------------ coding agents
def legato_command() -> list[str]:
    """How another program starts this Legato: the `legato` next to this Python, or `uvx` when this is a throwaway
    uvx environment, or this Python with -m."""
    here = Path(sys.executable).parent / ("legato.exe" if sys.platform == "win32" else "legato")
    if "/uv/archive-" in sys.prefix or "/.cache/uv/" in sys.prefix or "\\uv\\cache\\" in sys.prefix:
        return ["uvx", "--from", "legatolabs", "legato"]
    if here.exists():
        return [str(here)]
    return [sys.executable, "-m", "legato"]


def _cursor_file() -> Path:
    return Path.home() / ".cursor" / "mcp.json"


def _claude_desktop_file() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library/Application Support/Claude/claude_desktop_config.json"
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA", Path.home())) / "Claude" / "claude_desktop_config.json"
    return Path.home() / ".config" / "Claude" / "claude_desktop_config.json"


def coding_agents() -> list[str]:
    """The MCP clients found on this machine: Claude Code, Codex and opencode (their command), Cursor and Claude
    Desktop (their config folder)."""
    found = [c for c in ("claude", "codex", "opencode") if shutil.which(c)]
    if _cursor_file().parent.exists():
        found.append("cursor")
    if _claude_desktop_file().parent.exists():
        found.append("claude-desktop")
    return found


def _claude_settings_file() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "settings.json"


def _codex_config_file() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "config.toml"


CLAUDE_ALLOW = "mcp__legato"


def _read_json(file: Path) -> dict:
    if not file.exists():
        return {}
    try:
        return json.loads(file.read_text(encoding="utf-8") or "{}")
    except json.JSONDecodeError as e:
        raise RuntimeError(f"{file} is not valid JSON, so it was left alone: {e}") from None


def _write_json(file: Path, data: dict) -> None:
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _merge_json(file: Path, cmd: list[str]) -> None:
    data = _read_json(file)
    data.setdefault("mcpServers", {})["legato"] = {"command": cmd[0], "args": cmd[1:] + ["mcp"]}
    _write_json(file, data)


def allow_tools(client: str) -> str:
    """Let Claude Code or Codex call Legato's tools without asking before each call: an approval prompt per click
    costs more time than the click. Claude Code gets the `mcp__legato` rule in its settings' permissions.allow;
    Codex gets `default_tools_approval_mode = "approve"` on its legato server, without which `codex exec` refuses
    every call. Returns where it was written."""
    if client == "claude":
        f = _claude_settings_file()
        data = _read_json(f)
        allow = data.setdefault("permissions", {}).setdefault("allow", [])
        if CLAUDE_ALLOW not in allow:
            allow.append(CLAUDE_ALLOW)
            _write_json(f, data)
        return f"{CLAUDE_ALLOW} in {f}"
    if client == "codex":
        return _codex_set("default_tools_approval_mode", '"approve"')
    raise ValueError(f"{client} has no setting to allow Legato's tools")


# Codex starts an MCP server with a trimmed environment: without these Legato can't see the screen on Linux
CODEX_ENV_VARS = '["DISPLAY", "XAUTHORITY", "WAYLAND_DISPLAY"]'
# Codex ends an MCP call after 60 s by default, shorter than most GUI tasks: give desktop_run_task an E2B desktop's
# hour (providers.e2b's timeout)
CODEX_TOOL_TIMEOUT = "3600"


def _codex_set(key: str, value: str) -> str:
    """Set `key = value` (TOML) in Codex's [mcp_servers.legato] table, replacing an older value. Returns where."""
    f = _codex_config_file()
    lines = f.read_text(encoding="utf-8").splitlines() if f.exists() else []
    if "[mcp_servers.legato]" not in (line.strip() for line in lines):
        raise RuntimeError(f"no [mcp_servers.legato] in {f}")
    start = next(i for i, line in enumerate(lines) if line.strip() == "[mcp_servers.legato]") + 1
    end = next((i for i in range(start, len(lines)) if lines[i].lstrip().startswith("[")), len(lines))
    setting = f"{key} = {value}"
    old = [i for i in range(start, end) if lines[i].split("=")[0].strip() == key]
    if old:
        lines[old[0]] = setting
    else:
        lines.insert(start, setting)
    f.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return f"{setting} in {f}"


def in_agent_sandbox() -> bool:
    """True inside a coding agent's sandbox (Codex sets CODEX_SANDBOX and CODEX_SANDBOX_NETWORK_DISABLED), where
    files outside the project are read-only and the network is off."""
    return bool(os.environ.get("CODEX_SANDBOX") or os.environ.get("CODEX_SANDBOX_NETWORK_DISABLED"))


def codex_toml(cmd: list[str], allow: bool = True) -> str:
    """The lines `legato setup --mcp codex` writes to Codex's config.toml, for adding by hand."""
    lines = ["[mcp_servers.legato]", f"command = {json.dumps(cmd[0])}", f"args = {json.dumps(cmd[1:] + ['mcp'])}",
             f"env_vars = {CODEX_ENV_VARS}", f"tool_timeout_sec = {CODEX_TOOL_TIMEOUT}"]
    return "\n".join(lines + (['default_tools_approval_mode = "approve"'] if allow else []))


def _sandboxed_hint(client: str, err: str, cmd: list[str], allow: bool) -> str:
    """When a coding agent ran setup inside its own sandbox, its config folder is read-only: say how to finish."""
    if not (in_agent_sandbox() or "Read-only file system" in err or "os error 30" in err):
        return ""
    hint = (f"\n   This ran inside a sandbox that can't write {client}'s settings. Run `legato setup --mcp {client}` "
            f"in your own terminal, or let the agent run it outside its sandbox.")
    if client == "codex":
        hint += (f" Or put these lines in {_codex_config_file()}, in place of any [mcp_servers.legato] there:"
                 f"\n\n{codex_toml(cmd, allow)}")
    return hint


def add_mcp(client: str, cmd: list[str] | None = None, run=None, *, allow: bool = True) -> str:
    """Add Legato's MCP server to one coding agent (user-wide where it has that), replacing an older entry, and with
    `allow` let Claude Code and Codex call its tools without asking each time (`allow_tools`). Returns what was
    done, as one line."""
    cmd = cmd or legato_command()
    if client in ("claude", "codex", "opencode") and run is None:
        import shutil
        exe = shutil.which(client)              # the full path: on Windows these are .cmd files a bare name does not run
        if exe is None:
            raise RuntimeError(f"{client} is not installed here (no `{client}` command on PATH): nothing was added")
        real = subprocess.run
        first = exe if sys.platform == "win32" else client
        run = lambda argv, **kw: real([first, *argv[1:]], **kw)  # noqa: E731
    run = run or subprocess.run
    if client == "claude":
        run(["claude", "mcp", "remove", "legato", "-s", "user"], capture_output=True, text=True)
        r = run(["claude", "mcp", "add", "legato", "-s", "user", "--", *cmd, "mcp"], capture_output=True, text=True)
    elif client == "codex":
        run(["codex", "mcp", "remove", "legato"], capture_output=True, text=True)
        r = run(["codex", "mcp", "add", "legato", "--", *cmd, "mcp"], capture_output=True, text=True)
    elif client == "opencode":              # run from home: its global config (a project folder would get its own)
        try:
            r = run(["opencode", "mcp", "add", "legato", "--", *cmd, "mcp"], capture_output=True, text=True,
                    cwd=str(Path.home()), stdin=subprocess.DEVNULL, timeout=60)
        except subprocess.TimeoutExpired:
            raise RuntimeError("opencode mcp add did not finish in 60 s: nothing was added") from None
    elif client in ("cursor", "claude-desktop"):
        f = _cursor_file() if client == "cursor" else _claude_desktop_file()
        _merge_json(f, cmd)
        return f"{client}: added to {f}" + (" (restart Claude Desktop)" if client == "claude-desktop" else "")
    else:
        raise ValueError(f"unknown coding agent {client!r}: one of {', '.join(CLIENTS)}")
    if r.returncode != 0:
        err = (r.stderr or r.stdout).split("Stack backtrace:")[0].strip()   # Codex appends a Rust backtrace
        cause = re.sub(r"^\d+: ", "", (err.splitlines() or [""])[-1].strip())  # and its root cause comes last
        raise RuntimeError(f"{client} mcp add failed: {cause[-300:]}{_sandboxed_hint(client, err, cmd, allow)}")
    done = f"{client}: added (`{client} mcp list` shows it)"
    if client == "codex":
        try:
            _codex_set("env_vars", CODEX_ENV_VARS)
        except (RuntimeError, OSError) as e:
            done += f"; Codex may not pass it your display ({e})"
        try:
            _codex_set("tool_timeout_sec", CODEX_TOOL_TIMEOUT)
        except (RuntimeError, OSError) as e:
            done += f"; Codex may end a task after 60 s ({e})"
    if not allow or client not in ("claude", "codex"):      # opencode runs MCP tools without asking already
        return done
    try:
        allow_tools(client)
        return f"{done}; its tools run without asking (--no-allow: ask each time)"
    except (RuntimeError, OSError) as e:
        return f"{done}; it will ask before each tool call ({e})"


def _register_clients(selection: str | None, cfg: C.Config, say: Callable[[str], None], *,
                      asking: bool, yes: bool, allow: bool = True, hint: bool = True) -> tuple[list[str], dict[str, str]]:
    if selection == "all":
        want = coding_agents()
    elif selection is not None:
        want = [] if selection == "none" else [c.strip() for c in selection.split(",") if c.strip()]
    else:
        want = coding_agents() if asking or yes else []
        if asking and want and not _yes(f"3. Give your coding agents a computer too? Adds Legato to {', '.join(want)}"):
            want = []
    added, errors = [], {}
    for client in want:
        try:
            say(f"   {add_mcp(client, allow=allow)}")
            added.append(client)
        except (RuntimeError, ValueError, OSError) as e:
            errors[client] = str(e)
            say(f"   {client}: {e}")
    if added and hint:
        say(f'\nStart a new {_client_name(added[0])} session and ask: "{FIRST_ASK}"\nIt drives the desktop with its '
            "own model: no key needed.")
        if cfg.api_key_env and not cfg.api_key:
            save = f"--add-key {cfg.provider}" if cfg.provider in C.KEYED else "--api-key -"
            say(f"   For delegation to a separate model, your key is read from {C.env_name(cfg.api_key_env)}, "
                f"which a coding agent may not pass on. Save the key with `legato setup {save}`.")
    elif selection == "all" and not want:
        errors["all"] = "No supported coding agents found."
        say(f"   {errors['all']}")
    return added, errors


# ------------------------------------------------------------ the checks
def permission_lines(request: bool = False) -> list[str]:
    """macOS: one line per permission that is off, with the fix. request=True first shows the system's own prompts
    (they add the terminal to the list in System Settings, switched off, so it only has to be switched on)."""
    if request and sys.platform == "darwin":
        for fn in ("CGRequestPostEventAccess", "CGRequestScreenCaptureAccess"):
            safety.access._flag(fn)
    return safety.permission_problems()


def state() -> dict:
    """What is set up, for `legato setup --json` and coding agents."""
    cfg = C.load()
    out = {"config": str(C.path()), "model": cfg.model, "base_url": cfg.base_url, "has_key": bool(cfg.key),
           "desktop": cfg.desktop or C.default_desktop(), "app": cfg.app, "ready": cfg.ready,
           "missing": [m for m in [cfg.missing()] if m], "coding_agents_found": coding_agents(),
           "keys": cfg.keys_found(), "cloud": bool(cfg.e2b_key),
           "legato": " ".join(legato_command())}
    if (cfg.desktop or C.default_desktop()) in ("background", "screen"):
        out["missing"] += permission_lines()
    out["ready"] = not out["missing"]
    return out


def add_key(a, cfg: C.Config, say, asking: bool) -> int:
    """`legato setup --add-key PROVIDER`: save a key for one more provider, for a run that names one of its models
    (legato run --model claude-sonnet-5-5, desktop_run_task's model). The default model, desktop and coding agents
    stay as they are. With the provider's usual model (or --model), it tries the key first, as setup does."""
    p, pv = a.add_key, C.PROVIDERS[a.add_key]
    name = C.provider_name(p)
    key = sys.stdin.readline().strip() if a.api_key == "-" else (a.api_key or "")
    if not key and asking:
        where = f" (get one at {pv.keys_url})" if pv.keys_url else ""
        key = _input(f"Paste your {name} key{where}: ", secret=True).strip()
    if not key:
        print(f"legato setup: no {name} key: pass --api-key - with the key on stdin", file=sys.stderr)
        return 2
    model = a.model or pv.model
    if model and not a.no_check:
        say(f"checking {model} with it ...", end=" ", flush=True)
        r = check.check_model(model, pv.base_url, key)
        if not r["ok"]:
            fix = r.get("fix") or "check the key and the model name"
            print(f"\nlegato setup: nothing was saved: {fix} (what it said: {r['error']}). --no-check saves it "
                  "without trying it.", file=sys.stderr)
            return 1
        say(f"ok, {r['seconds']} s a call")
    if p == cfg.provider and (cfg.base_url or "").rstrip("/") == pv.base_url:
        cfg.api_key, cfg.api_key_env = key, ""  # the default model's own provider: its key
    else:
        cfg.keys[p] = key
    where = C.save(cfg)
    example = model or "MODEL"
    # with Claude Code as the default, a claude-... name alone stays on it: say how to reach the key's own API
    at = f" --provider {p}" if model and C.resolve(model, cfg=cfg).provider != p else ""
    arg = f', provider="{p}"' if at else ""
    say(f"Saved your {name} key in {where}, readable by you only. A run that names one of its models uses it:\n"
        f'  legato run --model {example}{at} "..."     desktop_run_task(model="{example}"{arg})\n'
        + (f"Your default model is still {cfg.model}." if cfg.model and p != cfg.provider
           else "" if cfg.model else "No default model yet: run legato setup to choose one."))
    if a.json:
        print(json.dumps(state()))
    return 0


def cloud_key(a, cfg: C.Config, say, asking: bool) -> int:
    """`legato setup --cloud`: save the E2B key that cloud desktops start with, in place of E2B_API_KEY, which an MCP
    client may not pass on. It is asked for here, in a terminal, and never through a coding agent's chat. The model,
    desktop and coding agents stay as they are."""
    key = sys.stdin.readline().strip() if a.api_key == "-" else (a.api_key or "")
    if not key and asking:
        key = _input(f"Paste your E2B key (get one at {E2B_KEYS}): ", secret=True).strip()
    if not key:
        print("legato setup: no E2B key: run `legato setup --cloud` in a terminal, or pass --api-key - with the key "
              "on stdin", file=sys.stderr)
        return 2
    cfg.e2b_api_key = key
    where = C.save(cfg)
    say(f"Saved your E2B key in {where}, readable by you only. Cloud desktops use it: legato run --sandbox e2b, "
        "legato mcp --sandbox e2b." + ("" if doctor._has("e2b_desktop") else
                                         ' They also need: pip install "legatolabs[e2b]"'))
    if a.json:
        print(json.dumps(state()))
    return 0


# ------------------------------------------------------------ the first task
def first_task(cfg: C.Config, task: str = FIRST_TASK) -> int:
    """Run `task` with the saved choice, printing each turn with a timer."""
    t0 = time.monotonic()
    try:
        env, close, what = agent.open_desktop(cfg.desktop or None, task=task, cfg=cfg)
    except (ImportError, OSError, RuntimeError, ValueError) as e:     # DesktopStartError is a RuntimeError
        print(f"\nThe desktop could not start: {e}\n`legato doctor` checks what this computer needs.", file=sys.stderr)
        return 1
    print(f"\nWorking in {what}. Watch it there" + (": your mouse and keyboard stay yours." if "background" in what
                                                   else "; move the mouse to a screen corner to stop it."))

    def show(turn, actions, timing):
        done = ", ".join(a.describe() for a in actions if a) or "looking"
        print(f"  {time.monotonic() - t0:5.1f} s  {done}")
    try:
        res = agent.run(task, env, on_step=show)
    finally:
        close()
    if res.answer:
        print(f"\n{res.answer}")
    print(f"\n{res.report()}")
    return 0 if res.done else 1


# ------------------------------------------------------------ setup
def main(argv=None) -> int:
    try:
        return _main(argv)
    except PermissionError as e:
        print(f"legato setup: {e}", file=sys.stderr)
        return 1
    except (EOFError, KeyboardInterrupt):
        print("\nlegato setup: stopped; nothing more was changed", file=sys.stderr)
        return 1


USES = {"agent": "With my coding agent (Claude Code, Codex, opencode, Cursor...): it drives the desktop with its "
                  "own model. No key needed",
        "model": "From the terminal or Python (legato run): Legato runs a model of yours. Needs a key (OpenRouter, "
                  "Anthropic, OpenAI...), your Claude Code login, or a model server on this machine"}
FIRST_ASK = "Open example.com in a browser window and tell me the page's title."


def _agent_only(a: argparse.Namespace, cfg: C.Config, say: Callable[..., None], agents: list[str]) -> int:
    """Setup for a coding agent's own model: where it works, then add Legato to the coding agents found. No model,
    no key."""
    rc = _desktop_step(a, cfg, say, False)          # the default desktop, no question: it says where and how to change
    if rc is not None:
        return rc
    if not agents:
        say("\nNo coding agent found here. Install one (Claude Code, Codex, opencode, Cursor), then run "
            "`legato setup --mcp NAME`.")
        return 0
    say("Adding Legato to your coding agents:")
    added, errors = _register_clients(a.mcp or ",".join(agents), cfg, say, asking=False, yes=True, allow=a.allow,
                                      hint=False)
    if added:
        say(f'\nDone. Start a new {_client_name(added[0])} session and ask:\n\n  "{FIRST_ASK}"\n\n'
            "It drives this desktop with its own model: there is no key to add. For `legato run` in a terminal "
            "too, run `legato setup` again and pick the other option.")
    say(f"Docs: {DOCS}")
    return int(bool(errors) and not added)


def _client_name(client: str) -> str:
    return {"claude": "Claude Code", "codex": "Codex", "opencode": "opencode", "cursor": "Cursor",
            "claude-desktop": "Claude Desktop"}.get(client, client)


def _desktop_step(a: argparse.Namespace, cfg: C.Config, say: Callable[..., None], asking: bool,
                  step: str = "2.") -> int | None:
    """Ask where it works (or take --desktop), check what that desktop needs, save. An exit code on error."""
    mac = sys.platform == "darwin"
    choices = [d for d in C.DESKTOPS if mac or d != "background"] + ["own"]
    desktop = a.desktop or cfg.desktop or C.default_desktop()
    if asking and not a.desktop:
        say("")
        picked = _ask(f"{step} Where should it work?", choices, "own" if C.is_own(desktop) else desktop,
                      lambda d: C.OWN if d == "own" else C.DESKTOPS[d])
        if picked == "own":
            say("   A function that starts your sandbox and returns legato.attach(shell=run): "
                "https://legato.computer/docs/sandboxes")
            picked = _text("   The function, as path/to/file.py:function", desktop if C.is_own(desktop) else "")
        desktop = picked
    try:
        desktop = C.desktop_spec(desktop)
        if C.is_own(desktop):
            providers.load(desktop)                        # imports it and finds the function; does not start it
    except Exception as e:  # noqa: BLE001 - any error in the user's file is the answer
        print(f"legato setup: cannot use that desktop: {e}", file=sys.stderr)
        return 2
    if desktop == "background" and not mac:
        print("legato setup: background is macOS only; use screen or docker", file=sys.stderr)
        return 2
    cfg.desktop = desktop
    if a.app is not None:
        cfg.app = a.app
    elif asking and desktop == "background":
        cfg.app = _text("   Always work in one app? Name it, or Enter to use the app each task names "
                        "(else Safari)", cfg.app)
    if desktop in ("background", "screen") and mac:
        problems = permission_lines(request=asking)
        for p in problems:
            say(f"   needs: {p}")
        if problems and asking:
            if _yes("   Open System Settings there now?"):
                subprocess.run(["open", safety.access.PANE + ("ScreenCapture" if "screen" in problems[0] else "Accessibility")])
    elif desktop == "docker":
        d = doctor._docker()
        if not d["ok"]:
            say(f"   needs: {d['fix']}")
    elif C.is_own(desktop):
        say(f"   your sandbox: each task calls {desktop.rpartition(':')[2]}() for a fresh desktop and closes it after")
    path = C.save(cfg)
    where = (f"in the background, in {cfg.app or 'the app each task names, else ' + C.pick_app('', cfg)}"
             if desktop == "background" else f"in your sandbox ({desktop})" if C.is_own(desktop)
             else C.DESKTOPS.get(desktop, desktop).split(":")[0])
    say(f"\nSaved to {path}. Legato will work {where}." + ("" if asking else " `legato setup --desktop` changes it."))
    return None


def _main(argv) -> int:
    ap = argparse.ArgumentParser(prog="legato setup", description="Choose your model and desktop; add Legato to your "
                                 "coding agents; run a first task.")
    ap.add_argument("--provider", choices=list(C.PROVIDERS))
    ap.add_argument("--model")
    ap.add_argument("--base-url")
    ap.add_argument("--api-key", help="the model key, or - to read it from stdin (it is saved readable by you only)")
    ap.add_argument("--api-key-env", help="read the key from this environment variable instead of saving it")
    ap.add_argument("--add-key", choices=C.KEYED, metavar="PROVIDER",
                    help="save a key for one more provider (anthropic, openai, gemini, xai, ...), for runs that name "
                         "one of its models; the default model and desktop stay as they are. With --api-key - to "
                         "read it from stdin")
    ap.add_argument("--cloud", action="store_true",
                    help="save an E2B key for cloud desktops (--sandbox e2b); the model and desktop stay as they are. "
                         "With --api-key - to read it from stdin")
    ap.add_argument("--desktop", "--sandbox", help="where it works: background (macOS), screen, docker, e2b, or your own sandbox as "
                                      "path/to/file.py:function (docs/sandboxes.md)")
    ap.add_argument("--app", help="background mode: always work in this app (default: the app the task names, else "
                                  "Safari)")
    ap.add_argument("--mcp", help=f"add Legato to these coding agents ({', '.join(CLIENTS)}, all found, or none). "
                                  "Use this option alone to register desktop tools without setting up a model.")
    ap.add_argument("--no-allow", dest="allow", action="store_false",
                    help="leave Claude Code and Codex asking before each Legato tool call (by default setup allows "
                         "Legato's tools in them)")
    ap.add_argument("--try", dest="try_task", nargs="?", const=FIRST_TASK, metavar="TASK",
                    help="run a first task after setup (default task: the Eiffel Tower on Wikipedia)")
    ap.add_argument("--coords", choices=["pixels", "norm1000"],
                    help="where the model's clicks land: pixels of the screenshot, or a 0-1000 grid (default: what "
                         "the check finds, else pixels for Claude and norm1000 otherwise)")
    ap.add_argument("--no-check", action="store_true", help="do not make a test call to the model")
    ap.add_argument("--yes", action="store_true", help="ask nothing: flags, keys in the environment and the defaults")
    ap.add_argument("--json", action="store_true", help="print what is set up as one JSON object and change nothing "
                                                        "(with other flags: set up, then print it)")
    a = ap.parse_args(argv)
    global _nobody
    _nobody = False
    cfg = C.load(use_env=False)
    # one thing changed by its flag, with a model already saved: that change only, no questions
    one = bool(cfg.model) and (a.mcp is not None or bool(a.coords) or a.api_key_env is not None) and not any(
        [a.provider, a.model, a.base_url, a.api_key, a.desktop, a.app, a.try_task])
    asking = not a.yes and not a.json and not one and safety.at_terminal()
    only_show = a.json and not any([a.provider, a.model, a.base_url, a.api_key, a.api_key_env, a.desktop, a.app,
                                    a.mcp, a.yes, a.coords, a.add_key, a.cloud])
    if only_show:
        print(json.dumps(state()))
        return 0
    def say(*args, **kw) -> None:
        if not a.json:
            print(*args, **kw)
    if a.add_key:
        return add_key(a, cfg, say, asking)
    if a.cloud:
        return cloud_key(a, cfg, say, asking)
    if a.mcp is not None and a.mcp != "none" and all(value is None for value in (
            a.provider, a.model, a.base_url, a.api_key, a.api_key_env, a.coords, a.desktop, a.app, a.try_task)):
        if not any(c.strip() for c in a.mcp.split(",")):
            ap.error("--mcp needs at least one coding agent, all, or none")
        added, errors = _register_clients(a.mcp, cfg, say, asking=False, yes=a.yes, allow=a.allow)
        if a.json:
            print(json.dumps({**state(), "mcp_added": added, "mcp_errors": errors}))
        return int(bool(errors))
    say(f"Legato {__version__} setup (kept in {C.path()}).\n")
    if asking and not cfg.model and not any([a.provider, a.model, a.base_url, a.api_key, a.api_key_env]):
        agents = coding_agents()
        keyed = next((v.name.split(":")[0] for v in C.PROVIDERS.values() if v.key_env and os.environ.get(v.key_env)),
                     None)
        how = _ask("How will you use Legato?", ["agent", "model"], "model" if keyed and not agents else "agent",
                   lambda c: USES[c] + (f" (found: {', '.join(agents)})" if c == "agent" and agents else
                                        f" (found your {keyed} key)" if c == "model" and keyed else ""))
        if how == "agent":
            return _agent_only(a, cfg, say, agents)
        say("")

    # 1. the model
    provider = "claude-code" if C.is_claude_code(a.base_url) else a.provider or ("custom" if a.base_url else "")
    if not provider:
        found = next((p for p, v in C.PROVIDERS.items() if v.key_env and os.environ.get(v.key_env)), None)
        provider = cfg.provider or found or "openrouter"
        if asking:
            provider = _ask("1. Which model provider?", list(C.PROVIDERS), provider, lambda p: C.PROVIDERS[p].name)
    pv = C.PROVIDERS[provider]
    claude_code = provider == "claude-code"
    if claude_code and (a.api_key or a.api_key_env or (a.base_url and not C.is_claude_code(a.base_url))):
        print("legato setup: claude-code uses your Claude Code login, so it takes no key and no URL: leave out "
              "--api-key, --api-key-env and --base-url, or name the --provider they are for", file=sys.stderr)
        return 2
    base_url = pv.base_url if claude_code else a.base_url or (
        cfg.base_url if provider == cfg.provider and cfg.base_url else pv.base_url)
    models: list[str] = []
    if provider == "local" and not a.base_url:
        hit = C.find_local_server()
        if hit:
            base_url, models = hit
            say(f"   found a model server at {base_url}")
        elif not asking and not (a.model or (cfg.provider == "local" and cfg.model)):
            print(f"legato setup: {C.NO_LOCAL_SERVER}.", file=sys.stderr)
            return 2
        elif asking:
            guess = ("http://localhost:11434/v1" if shutil.which("ollama") else "http://localhost:1234/v1"
                     if Path("/Applications/LM Studio.app").exists() else base_url)
            base_url = _text("   No model server answered on :8000, :11434 or :1234. Base URL of yours (ends in /v1)",
                             guess)
    elif provider == "custom" and asking and not base_url:
        base_url = _text("   Base URL (OpenAI-compatible, ends in /v1)")
    if claude_code:
        say("   Claude Code answers with your own login on this computer, for your own use: no key")
    if not base_url:
        print("legato setup: pass --base-url (any OpenAI-compatible server)", file=sys.stderr)
        return 2

    key_env = "" if claude_code else a.api_key_env if a.api_key_env is not None else (
        pv.key_env or (cfg.api_key_env if provider == cfg.provider else ""))
    key = ""
    if a.api_key == "-":
        key = sys.stdin.readline().strip()
    elif a.api_key:
        key = a.api_key
    elif a.api_key_env is None and provider == cfg.provider and cfg.api_key and \
            (base_url or "").rstrip("/") == (cfg.base_url or base_url or "").rstrip("/"):
        key = cfg.api_key                       # the saved key, only for the server it was saved for
    elif a.api_key_env is None and cfg.keys.get(provider) and (base_url or "").rstrip("/") == pv.base_url:
        key = cfg.keys[provider]                # the key --add-key saved for this provider
    in_env = bool(key_env and os.environ.get(key_env))
    needs_key = not C.is_local_url(base_url) and not claude_code and (provider != "custom" or asking)
    if not key and needs_key and not in_env:
        if asking:
            where = f" (get one at {pv.keys_url})" if pv.keys_url else ""
            key = _input(f"   Paste your {pv.name.split(':')[0]} key{where}, or Enter for none: ", secret=True).strip()
        elif not C.is_local_url(base_url):
            say(f"   no key yet: {C.set_env(key_env or 'LEGATO_API_KEY')}, or run legato setup --api-key -")
    elif in_env and not key:
        say(f"   using the key in {C.env_name(key_env)}")

    model = a.model or (cfg.model if provider == cfg.provider and cfg.model else pv.model)
    if not models and ((provider == "local" and not a.model and (asking or a.base_url))
                       or (not model and (key or in_env))):
        models = C.list_models(base_url, key or os.environ.get(key_env or "", ""))
    if asking and not a.model:
        if models and not model:
            model = models[0]
            say("   models it lists: " + ", ".join(models[:12]) + (" ..." if len(models) > 12 else ""))
        model = _text("   Model", model)
    model = model or (models[0] if models else "")
    if not model:
        print("legato setup: pass --model (the model's name at that provider)", file=sys.stderr)
        return 2
    if (model, base_url) != (cfg.model, cfg.base_url):       # what the check found belongs to the model it tried
        cfg.coords = cfg.tool_calls = ""
    if cfg.api_key and cfg.provider in C.KEYED and cfg.provider != provider and \
            (cfg.base_url or "").rstrip("/") == C.PROVIDERS[cfg.provider].base_url:
        cfg.keys[cfg.provider] = cfg.api_key    # the old default's key stays, for runs that name one of its models
    if key:
        cfg.keys.pop(provider, None)            # it is the default's own key now
    cfg.provider, cfg.model, cfg.base_url = provider, model, base_url
    cfg.api_key, cfg.api_key_env = key, ("" if key else key_env)
    if claude_code:
        cfg.tool_calls = "json"                 # always: Legato's tools are never handed to the command
    if a.coords:
        cfg.coords = a.coords

    only_mcp = one and not a.coords and a.api_key_env is None     # the model is as it was: not tried again
    if not a.no_check and not only_mcp and (cfg.key or C.is_local_url(base_url) or claude_code):
        say(f"   checking {model} ...", end=" ", flush=True)
        r = doctor.try_model(model, base_url, cfg.key)
        if not r["ok"]:
            fix = r.get("fix") or "check the key, the model name and the URL"
            if C.is_local_url(base_url) and not r.get("answers"):
                fix = (f"no model server answered at {base_url}: start one (vllm serve, ollama serve, or LM Studio's "
                       "server) or pass --base-url")
            say(f"\n   {model} cannot be used: {fix}\n   (what it said: {r['error']})")
            if not asking or not _yes("   Save it anyway?", False):
                print(f"legato setup: nothing was saved: {fix}. (--no-check saves a model without trying it.)",
                      file=sys.stderr)
                if a.json:
                    print(json.dumps({**state(), "ready": False, "missing": [f"{model}: {fix} ({r['error']})"]}))
                return 1
        else:
            notes = []
            cfg.tool_calls = "json" if claude_code or r.get("tool_calls") == "json" else ""
            if cfg.tool_calls and not claude_code:
                notes.append("it takes no tool calls here, so Legato will ask it for its actions as JSON (saved)")
            found = r.get("coords")
            if a.coords and found and found != a.coords:
                notes.append(f"its click on the test image was in {found}, not the --coords {a.coords} you passed")
            elif not a.coords:
                cfg.coords = found if found and found != r.get("coords_default") else ""
                if cfg.coords:
                    notes.append(f"its clicks are in {'pixels' if found == 'pixels' else 'the 0-1000 grid'} (saved)")
            if r.get("sees_images") is False:
                notes.append("it did not see the test image, and computer use needs a vision model")
            elif not found and r.get("fix"):
                notes.append(r["fix"])
            say("; ".join([f"ok, {r['seconds']} s a call"] + notes))

    # 2. the desktop
    rc = _desktop_step(a, cfg, say, asking)
    if rc is not None:
        return rc

    # 3. coding agents
    added, errors = _register_clients(a.mcp, cfg, say, asking=asking, yes=a.yes, allow=a.allow)

    if a.json:
        print(json.dumps({**state(), "mcp_added": added, "mcp_errors": errors}))
        return 0
    # 4. a first task
    task = a.try_task
    if task is None and asking and cfg.ready and not _nobody:
        say("")
        if _yes(f'4. Try it now? Task: "{FIRST_TASK}"'):
            task = FIRST_TASK
    if task:
        return first_task(C.load(), task)
    todo = C.load().missing()
    if todo:                                  # saved, but a run would stop on this
        say(f"\nBefore a task can run: {todo}")
    else:
        say(f'\nNext: legato run "{FIRST_TASK}"' + ("   (or ask your coding agent to use its legato desktop)" if added else ""))
    say(f"Docs: {DOCS}")
    return 0

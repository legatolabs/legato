"""The first run: `legato` with no arguments says what to do next, and `legato init` writes a working agent.py.

    legato init                                   # your saved model and desktop (legato setup), or asks
    legato init --yes --model qwen/qwen3.8-27b    # no questions: the flags, the saved choice, or the defaults
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

from legato import config, safety
from legato.cli import setup
from legato.cli import doctor
from legato._version import __version__
from legato.desktops.background import other_browser
from legato.desktops.background.common import own_browser
from legato.config import BROWSERS_TESTED, set_env
from legato.cli.setup import _ask, _text

PROVIDERS = {
    "openrouter": ("https://openrouter.ai/api/v1", "OPENROUTER_API_KEY", "qwen/qwen3.8-27b",
                   "one key for Qwen, Claude, DeepSeek and more (openrouter.ai/keys)"),
    "local": ("http://localhost:8000/v1", "", "Qwen/Qwen3.5-9B",
              "a model server on this machine (vLLM, Ollama, LM Studio): no key, nothing leaves the machine"),
    "custom": ("", "", "", "any other OpenAI-compatible URL"),
    "claude-code": (config.CLAUDE_CODE_URL, "", config.PROVIDERS["claude-code"].model,
                    "your own Claude Code login on this computer, for your own use: no key"),
}
DESKTOPS = {
    "background": "one app's window on this Mac, worked without your mouse, so you keep using the Mac (macOS)",
    "local": "this whole screen: it moves your real mouse, so leave the computer alone while it runs",
    "docker": "a throwaway Linux desktop in Docker: the safest, it can't touch your files",
}
TESTED_APPS = ("Safari", "Firefox", "Google Chrome", "TextEdit")   # background mode is tested on these (tests/desktops/test_background_live.py)
DOCS = "https://legato.computer/docs"
SETUP_URL = "https://legato.computer/setup"
AGENT_PROMPT = f"Set up Legato for me: {SETUP_URL}"
EXAMPLE_TASK = "Open example.com and tell me the page's heading"   # a real, harmless task to paste as it is


def welcome() -> str:
    cfg = config.load()
    desk = cfg.desktop or config.default_desktop()
    if cfg.ready and cfg.default_from:            # no setup yet: a key in the environment picked the default
        now = (f"Not set up yet, and ready to run: using {cfg.default_from} from the environment with the default "
               f"model ({cfg.model}), on {desk}.\nlegato setup saves a choice.")
    elif cfg.ready:
        now = f"Set up: {cfg.model}{config.dot()}{desk}" + (f" ({cfg.app})" if cfg.app else "") + "   (legato setup to change)"
    else:
        now = "Not set up yet: start with legato setup."
    return f"""legato {__version__}: a fast computer-use runtime for any model.

  legato setup        choose your model and where it works, then watch a first task (about two minutes)
  legato run "..."    do a task, e.g. legato run "Find the next train from SF to San Jose on caltrain.com"
  legato mcp          a computer for Claude Code, Codex or Cursor (legato setup adds it to them)
  legato doctor       what is set up, and the fix for anything that is not
  legato init         write agent.py, to call Legato from your own Python

{now}

In Claude Code, Codex or Cursor? Tell it: "{AGENT_PROMPT}"
Docs: {DOCS}"""


def default_browser() -> str | None:
    """The app macOS opens web links with, by name ("Safari", "Google Chrome"), or None."""
    if sys.platform != "darwin":
        return None
    js = ("ObjC.import('AppKit'); var u = $.NSWorkspace.sharedWorkspace.URLForApplicationToOpenURL("
          "$.NSURL.URLWithString('https://example.com')); u ? u.path.js : ''")
    try:
        out = subprocess.run(["osascript", "-l", "JavaScript", "-e", js], capture_output=True, text=True,
                             timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return Path(out).stem or None


def agent_source(model: str, base_url: str, key_env: str | None, desktop: str, app: str | None, coords: str = "",
                 native_tools: bool = True) -> str:
    """Generate a runnable example using the same desktop and run lifecycle as the CLI."""
    quote = json.dumps
    key = f"os.environ.get({quote(key_env)}, \"\")" if key_env else ('""' if key_env == "" else "None")
    options = [f"desktop={quote(desktop)}", f"model={quote(model)}", f"base_url={quote(base_url)}", f"api_key={key}"]
    if app:
        options.append(f"app={quote(app)}")
    if coords:
        options.append(f"coords={quote(coords)}")
    if not native_tools:
        options.append("native_tools=False")
    arguments = ",\n    ".join(options)
    return f'''"""A computer-use agent written by Legato. Run: python agent.py "describe the task"."""
import os
import sys

import legato


def show(turn, actions, timing):
    print(f"turn {{turn + 1}}: {{', '.join(a.describe() for a in actions if a) or 'looking'}}")


task = " ".join(sys.argv[1:]) or {quote(EXAMPLE_TASK)}
result = legato.run(
    task,
    {arguments},
    max_steps=40,
    on_step=show,
)
if result.answer:
    print(result.answer)
print(result.report())
if not result.done:
    sys.exit(2 if result.status == "error" else 1)
'''


def missing(desktop: str, key_env: str | None) -> list[str]:
    """What still has to happen before agent.py runs, each with its fix."""
    out = []
    if key_env and not os.environ.get(key_env):
        where = " (get one at https://openrouter.ai/keys)" if key_env == "OPENROUTER_API_KEY" else ""
        out.append(f"set your model key: {set_env(key_env)}{where}")
    c = doctor.checks()
    if desktop in ("local", "screen", "background"):
        s = c["sandboxes"]["local"]
        if desktop == "background" and not doctor._has("ApplicationServices"):
            out.append('install the Mac extras: pip install "legatolabs[local]"')
        elif s.get("fix") and "permissions" not in s["fix"]:
            out.append(s["fix"])
        for name, p in (s.get("permissions") or {}).items():
            if p["ok"] is False:
                out.append(f"turn on {name.replace('_', ' ')}: {p['fix']}")
    elif (desktop == "docker" or desktop.startswith("docker:")) and not c["sandboxes"]["docker"]["ok"]:
        out.append(c["sandboxes"]["docker"]["fix"])
    return out


def init_main(argv=None) -> int:
    try:
        return _init(argv)
    except (EOFError, KeyboardInterrupt):
        print("\nlegato init: stopped; nothing was written", file=sys.stderr)
        return 1


def _init(argv) -> int:
    ap = argparse.ArgumentParser(prog="legato init", description="Pick a model and a desktop; write agent.py.")
    ap.add_argument("--provider", choices=list(PROVIDERS))
    ap.add_argument("--model")
    ap.add_argument("--base-url")
    ap.add_argument("--api-key-env", help="the environment variable holding the model key ('' for none)")
    ap.add_argument("--desktop", "--sandbox", help="screen (local), background, docker[:IMAGE], e2b, or a sandbox adapter")
    ap.add_argument("--app", help="with --desktop background: the app to work in (default: the app the task names, else Safari)")
    ap.add_argument("--out", default="agent.py")
    ap.add_argument("--force", action="store_true", help="overwrite --out if it exists")
    ap.add_argument("--yes", action="store_true", help="ask nothing: use the flags and the defaults")
    a = ap.parse_args(argv)
    setup._nobody = False
    asking = not a.yes and safety.at_terminal()
    out = Path(a.out)
    if out.exists() and not a.force:
        print(f"legato: {out} exists; pass --force to overwrite it, or --out another.py", file=sys.stderr)
        return 2

    saved = config.load(use_env=False)
    if not saved.ready and config.load().default_from:     # no setup yet: the default a key in the environment picks,
        saved = config.load()                              # which is what `legato run` is already using
        if not (a.provider or a.base_url or a.model):
            print(f"Using {saved.default_from} from the environment with the default model ({saved.model}); "
                  "legato setup saves another choice.")
    use_saved = saved.ready and not (a.provider or a.base_url or a.model)
    provider = ("claude-code" if config.is_claude_code(a.base_url) else
                a.provider or ("custom" if a.base_url else "openrouter"))
    if asking and not (a.provider or a.base_url or use_saved):
        provider = _ask("Which model?", list(PROVIDERS), "openrouter", lambda p: PROVIDERS[p][3])
    base_url, key_env, model, _ = PROVIDERS[provider]
    if use_saved:                                   # what legato setup chose
        base_url, model = saved.base_url, saved.model
        key_env = None if saved.api_key else saved.api_key_env
    if provider == "claude-code" and a.base_url and not config.is_claude_code(a.base_url):
        print("legato init: claude-code runs the `claude` command on this computer: leave out --base-url",
              file=sys.stderr)
        return 2
    base_url = a.base_url or base_url
    claude_code = config.is_claude_code(base_url)
    if claude_code and a.api_key_env:
        print("legato init: claude-code uses your Claude Code login and takes no key: leave out --api-key-env, or name "
              "the --provider it is for", file=sys.stderr)
        return 2
    key_env = "" if claude_code else a.api_key_env if a.api_key_env is not None else key_env
    model = a.model or model
    if asking and not use_saved:
        if not a.base_url and provider not in ("openrouter", "claude-code"):
            base_url = _text("Base URL (OpenAI-compatible, ends in /v1)", base_url)
        if not a.model:
            model = _text("Model name", model)
        if a.api_key_env is None and provider == "custom":
            key_env = _text("Environment variable with the key (empty for none)", "OPENAI_API_KEY")
    if not base_url or not model:
        print("legato: pass --base-url and --model (any OpenAI-compatible server)", file=sys.stderr)
        return 2

    mac = sys.platform == "darwin"
    choices = [d for d in DESKTOPS if mac or d != "background"]
    chosen = a.desktop or saved.desktop
    if asking and not chosen:
        chosen = _ask("Which desktop?", choices, "background" if mac else "local", lambda d: DESKTOPS[d])
    try:
        desktop = config.desktop_spec(chosen or config.default_desktop())
    except ValueError as e:
        print(f"legato init: {e}", file=sys.stderr)
        return 2
    kept = not a.desktop and bool(saved.desktop)
    if desktop == "background" and not mac:
        print("legato: --desktop background is macOS only; use local or docker", file=sys.stderr)
        return 2
    app = None
    if desktop == "background":
        browser = default_browser()
        app = a.app or saved.app or (browser if browser in BROWSERS_TESTED else "Safari")
        if asking and not a.app and not (kept and saved.app):
            app = _text("Which app should it work in? (any app, by name)", app)
        if other_browser(app) and own_browser(app) is None:
            print(f"legato: background mode works in Safari, Firefox and Chrome, not {app} yet (its keys and "
                  f"screenshots can reach your own {app} windows): use --app Safari, or --desktop local for the whole "
                  "screen", file=sys.stderr)
            return 2
        if app not in TESTED_APPS:
            print(f"note: background mode is tested on {', '.join(TESTED_APPS)}. {app} may not show all of its "
                  f"window to macOS Accessibility; if clicks do nothing, try --app Safari.")

    same = use_saved and (model, base_url) == (saved.model, saved.base_url)
    source = agent_source(model, base_url, key_env, desktop, app, coords=saved.coords if same else "",
                          native_tools=not (claude_code or (same and saved.tool_calls == "json")))
    try:
        with out.open("w" if a.force else "x", encoding="utf-8") as generated:
            generated.write(source)
    except OSError as e:
        print(f"legato init: could not write {out}: {e}", file=sys.stderr)
        return 2
    where = "with your Claude Code login" if claude_code else f"at {base_url}"
    print(f"\nWrote {out}: {model} {where}, " + (f"working in {app}'s window" if app else f"desktop: {desktop}"))
    todo = [t for t in [config.claude_missing() if claude_code else None] if t] + missing(desktop, key_env)
    if todo:
        print("\nBefore it runs:")
        for t in todo:
            print(f"  - {t}")
    print(f'\nThen: python {out} "{EXAMPLE_TASK}"')
    print(f"To use it in your own code, copy the lines in {out}. Docs: {DOCS}")
    return 0

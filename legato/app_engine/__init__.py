"""The engine behind the Legato Mac app (app/macos): the agent loop on this Mac, driven in JSON lines.

The app starts `legato app-engine` as a child process and talks to it on stdin and stdout, one JSON object per line.
The app owns the screen and the person: screenshots (without its own windows), the ghost cursor, pause and take
over, the yes/no questions, the key in Keychain and the history view. The engine owns the model loop
(`Harness.begin/decide/feed`) and the input, which is `legato.local()`'s macOS driver unchanged.

App to engine:
    {"type": "run", "id", "task", "context", "model", "base_url", "api_key", "max_steps", "max_cost_usd", "image_max",
     "wait_scope", "shell", "runs_dir"}
    {"type": "stop"}
    {"type": "amend", "id", "text"}                    the person adds to the running task (merged as a new instruction)
    {"type": "test", "model", "base_url", "api_key"}
    {"type": "claude", "do": "status" | "sign_in" | "cancel"}   the Claude Code login (legato.claude_code)
    {"type": "reply", "id", ...}                      the answer to a request

Engine to app:
    {"type": "ready", "version", "pid", "screen": [w, h]}
    {"type": "event", "event": "run_started" | "thinking" | "plan" | "step" | "requirements" | "finished" | "test_result" |
     "claude", ...}
    {"type": "request", "id", "method": "capture" | "will_act" | "confirm" | "auth_handoff", ...}   the engine waits for the reply
    {"type": "notify", "method": "acted"}             the action's input events have all been posted

`max_cost_usd` (0 or missing: no cap) ends the run with status "cost_cap" once the model calls' reported cost reaches
it. Only providers that report a cost (OpenRouter) count toward it.

A "requirements" event ({"id", "items": [Requirement as a dict, ...]}) comes whenever the run's requirements list
changes. A requirement the plan marks verified right after an applescript step with a `check` gets that check's output
as its evidence, and stays unverified while its values are not all in it.

A "claude" event ({"state": "missing" | "signed_out" | "signing_in" | "signed_in" | "error", "plan", "error", "url"})
answers each "claude" message, and comes again as the sign-in goes on.

`will_act` is asked before every action, with the action in screen points (origin top left of the main display).
The app answers {"go": true}, {"stop": why}, {"deny": why} or {"replan": note}: replan drops the rest of the turn and
shows the model a fresh screenshot with the note (after the person paused the run or took over).

engine.py is the process and its messages, run.py one task (`Run`), link.py the JSON-lines link, mac_tools.py the
shell, AppleScript and quit tools a run gives the model.
"""
from legato.app_engine.engine import Engine, main, test_connection
from legato.app_engine.link import REPLAN_NOTE, Link
from legato.app_engine.mac_tools import QUIT_HINT, _app_plan_system, applescript_tool, quit_apps_tool, shell_tool
from legato.app_engine.run import (AMEND_NOTE, CHECK_MISSING, CONTEXT_NOTE, FOLLOW_NOTE, REPEAT_NOTE, Replan, Run,
                                   StopNow, app_env, known_routine)
# the shell's safety and the Mac's shell and AppleScript tools live in legato.safety and legato.tools; their old
# names stay importable from here
from legato.safety.rules import (_ASK_PROGRAMS, _EXECUTABLE, _FETCH_RUN, _INLINE, _INLINE_RISK, _INNER,  # noqa: F401
                                 _PRIVATE_DATA as _PRIVATE, _RUNNERS, _RUNS_HIDDEN, _SCRIPT_ASK, _SCRIPT_DELETE,
                                 _SECRET_ENV, _SEPARATORS, _SHELL_C, _TELLS, _git_words, _only_unstages, _overwrites,
                                 _paths, _runs_a_download, _runs_one_of, _segments, _tokens, command_needs_ok,
                                 command_risk)
from legato.tools import (_OSASCRIPT, _SCHEME, _SCRIPT_QUIT, _STRING, _TROLL, APPLESCRIPT_APP_HINT,  # noqa: F401
                          SCRIPT_APPS, SHELL_HINT, Tool, ToolCall, _script_apps, _unescape, applescript, local_shell,
                          opened_app)

__all__ = ["AMEND_NOTE", "CHECK_MISSING", "CONTEXT_NOTE", "Engine", "FOLLOW_NOTE", "Link", "QUIT_HINT", "REPEAT_NOTE",
           "REPLAN_NOTE", "Replan", "Run", "StopNow", "app_env", "applescript_tool", "known_routine", "main",
           "quit_apps_tool", "shell_tool", "test_connection"]

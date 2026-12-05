"""The tools a Mac app run gives the model beside the screen: this Mac's shell and AppleScript, and quitting apps
the way the person would (the app does it, not AppleScript)."""
from __future__ import annotations

import re
from typing import Any, Callable

from legato import tools
from legato.app_engine.link import REPLAN_NOTE
from legato.loop import plan as plans
from legato.tools import Tool, applescript, local_shell


def shell_tool(ask: Callable[[str], bool], timeout_s: float = 30.0, max_chars: int = 4000,
               focus: Callable[[dict], Any] | None = None) -> Tool:
    """legato.tools.shell_tool, running commands with this module's local_shell."""
    return tools.shell_tool(ask, timeout_s, max_chars, focus, run=local_shell)


def applescript_tool(ask: Callable[[str], bool], timeout_s: float = 30.0, apps: tuple | None = None,
                     quits: bool = False) -> Tool:
    """legato.tools.applescript_tool, running scripts with this module's applescript."""
    return tools.applescript_tool(ask, timeout_s, apps, inner=applescript(timeout_s=timeout_s), quits=quits)


_app_plan_system = plans.app_plan_system      # the old name; the prompt lives in legato.loop.plan


# ------------------------------------------------------------------ quitting apps: the app does it, not AppleScript
QUIT_HINT = ("Quit apps on this Mac the way the person would, in about a second: keep is the apps to leave open; apps "
             "is the apps to quit (leave it out to quit every app with a window except keep; Finder and Legato always "
             "stay). The person is asked once, with the list. An app with unsaved changes is not left waiting: the "
             "person chooses to discard them or keep that app open, and the result says which apps quit. Use this to "
             "quit or close apps, never AppleScript, cmd+q or killall.")


_QUIT_ARGS = {"type": "object", "properties": {
    "keep": {"type": "array", "items": {"type": "string"}, "description": "quit_apps: apps to leave open"},
    "apps": {"type": "array", "items": {"type": "string"}, "description": "quit_apps: apps to quit (default: all but keep)"}}}


_ALWAYS_OPEN = {"finder", "legato", "legato test"}


def _app_names(v: Any) -> list[str]:
    """A list of app names from a list, or one name or "A, B" (models write all three)."""
    items = v if isinstance(v, list) else re.split(r"\s*,\s*", v) if isinstance(v, str) else []
    out = []
    for n in items:
        n = str(n).strip()
        if n.lower().endswith(".app"):
            n = n[:-4]
        if n:
            out.append(n)
    return out


def quit_apps_tool(request: Callable[..., dict], ask: Callable[[str], bool], task: str = "") -> Tool:
    """The `quit_apps` tool: the app lists the running apps and quits them (NSRunningApplication.terminate), so there
    is no Apple Event, no Automation prompt and nothing to wait on when an app has unsaved work. Measured on macOS 26:
    0.1-0.4 s an app; `tell app to quit` took the same on a clean app and blocked until the AppleScript timeout (30 s
    here) on one with unsaved changes. `ask` gets one yes for the list; an app still open after its quit (a save panel)
    is a second question, discard or keep it open, through the app's `confirm` with its own button labels. When the
    person's `task` already says to quit or close and names every app on the list, that is their yes: no question."""
    chose_keep: set[str] = set()                # apps the person kept open with their unsaved work, for this run
    quit_all: list[str] = []                    # every app quit this run, for the summary

    def handler(args: dict) -> str:
        keep, want = _app_names(args.get("keep")), _app_names(args.get("apps"))
        running = [a for a in (request("apps").get("apps") or []) if isinstance(a, str)]
        lower = {a.lower(): a for a in running}
        stay = {k.lower() for k in keep} | _ALWAYS_OPEN
        for clause in re.split(r"[.;!?\n]|(?:\b(?:and|but|then)\b|,)\s*(?=(?:(?:please|do)\s+)?(?:quit|close|exit)\b)",
                               task.casefold().replace("’", "'")):
            excluded = re.search(r"\b(?:keep|except(?: for)?|leave|apart from|other than|all but|never|do not|don't)\b", clause)
            if excluded:
                rest = clause[excluded.end():]
                for a in sorted(lower, key=len, reverse=True):      # "Safari Technology Preview" before "Safari"
                    named = r"(?<!\w)" + re.escape(a) + r"(?!\w)"
                    if re.search(named, rest):
                        stay.add(a)
                        rest = re.sub(named, " ", rest)
        if "apps" in args and not want:
            return "nothing to quit: the selected app list is empty."
        if want:
            targets = [lower[w.lower()] for w in want if w.lower() in lower and w.lower() not in stay]
            gone = [w for w in want if w.lower() not in lower]
        else:
            targets, gone = [a for a in running if a.lower() not in stay], []
        targets = list(dict.fromkeys(targets))
        chosen = [a for a in targets if a.lower() in chose_keep]
        targets = [a for a in targets if a.lower() not in chose_keep]
        if not targets:
            if chosen:
                return (f"nothing more to quit: the person chose to keep {', '.join(chosen)} open with its unsaved "
                        "changes. That is their answer; the task is done.")
            return "nothing to quit" + (f" ({', '.join(gone)} not running)" if gone else "") + \
                f". Open apps: {', '.join(running) or 'none'}."
        left = [] if want else [a for a in running if a not in targets and a.lower() not in _ALWAYS_OPEN]
        if not (want and _asked_to_quit(task, targets, running + quit_all)) and \
                not ask(f"quit {', '.join(targets)}" + (f" ({', '.join(left)} {'stays' if len(left) == 1 else 'stay'} open)" if left else "")):
            return "not run: the person said no to quitting these apps."
        r = request("quit_apps", apps=targets)
        if r.get("replan"):                     # paused before the quit: the task may have changed, nothing quit
            return "not run: " + REPLAN_NOTE.format(why=str(r["replan"]).strip())
        quit_, kept = [a for a in r.get("quit") or [] if isinstance(a, str)], []
        for app in [a for a in r.get("unsaved") or [] if isinstance(a, str)]:
            a = request("confirm", text=f"{app} has unsaved changes. Discard them and quit {app}?",
                        question=f"discard the unsaved changes in {app} and quit it",
                        yes="Discard and quit", no=f"Keep {app} open", once=True, title="Unsaved changes")
            discard = bool(a.get("allow"))
            done = request("resolve_unsaved", app=app, discard=discard)
            if done.get("quit"):
                quit_.append(app)
            elif not discard:
                chose_keep.add(app.lower())
                kept.append(app + ": kept open with its unsaved changes, as the person chose")
            else:
                kept.append(app + ": still open, its save panel is in front")
        unresolved = [app for app in r.get("still_open", []) if isinstance(app, str)]
        lines = [f"quit: {', '.join(quit_) or 'none'}"]
        if kept or chosen:
            lines.append("still open: " + "; ".join(kept + [c + ": kept open earlier, as the person chose"
                                                            for c in chosen]))
        if unresolved:
            lines.append("still open, review in the app: " + ", ".join(unresolved))
        if gone:
            lines.append(f"not running: {', '.join(gone)}")
        if left:
            lines.append(f"left open as asked: {', '.join(left)}")
        quit_all.extend(a for a in quit_ if a not in quit_all)
        still = [k.split(':')[0] for k in kept] + [c for c in chosen if c not in {k.split(':')[0] for k in kept}]
        handler.summary = (f"Quit {', '.join(quit_all)}." if quit_all else "Nothing quit.") + "".join(
            f" {k} stays open with its unsaved changes." for k in still)
        if unresolved:
            handler.summary += f" Review {', '.join(unresolved)} in the app."
        if any("as the person chose" in k for k in kept) or chosen:
            lines.append("That is the person's answer: don't quit those again; the task is done.")
        if unresolved or any("save panel is in front" in k for k in kept):
            return "error: not every app quit.\n" + "\n".join(lines)
        return "\n".join(lines)
    handler.summary = ""
    return Tool("quit_apps", QUIT_HINT, _QUIT_ARGS, handler)


def _asked_to_quit(task: str, targets: list[str], known: list[str]) -> bool:
    """Skip confirmation only for a complete affirmative command listing known apps."""
    command = re.fullmatch(r"(?:please\s+)?(?:quit|close|exit)\s+(.+?)[.!]?", task.strip(), re.I)
    if not command:
        return False
    names = {part.strip().casefold() for part in re.split(r",\s*(?:and\s+)?|\s+(?:and|&)\s+", command[1], flags=re.I)}
    return names <= {name.casefold() for name in known} and all(app.casefold() in names for app in targets)

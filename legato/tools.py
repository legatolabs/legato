"""Tools beside `computer`: give the model a shell (or your own functions) next to the screen.

    agent = legato.Harness(model, base_url, api_key, tools=[legato.tools.bash(env)])
    result = agent.run(task, env)

A tool's result goes back to the model as text in the next turn, ahead of the screenshot.
"""
from __future__ import annotations

import base64
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Union

from legato.safety import command_risk

if TYPE_CHECKING:
    from legato.desktops.env import Env

NAME = re.compile(r"^[A-Za-z0-9_-]{1,64}$")         # what OpenAI-compatible APIs accept as a function name
BASH_HINT = ("Run a shell command on the desktop's computer and get its output (stdout and stderr) and exit code. "
             "Use it to read or write files, check results and run programs; it is often faster than the screen. "
             "Start a GUI app in the background (nohup app >/dev/null 2>&1 &), or the command waits for it to exit.")
POWERSHELL_HINT = ("Run a PowerShell command on this Windows computer and get its output and exit code. Use it to read "
                   "or write files, check results and run programs; it is often faster than the screen. Start a GUI "
                   "app with Start-Process, or the command waits for it to exit.")


@dataclass
class Tool:
    """A tool the model can call beside `computer`. `handler(args)` returns the text the model sees next turn."""
    name: str
    description: str
    parameters: dict
    handler: Callable[[dict], str]
    runs: str = ""                       # for a shell tool: what runs its commands ("bash", "PowerShell")

    def __post_init__(self) -> None:
        if not NAME.match(self.name):
            raise ValueError(f"tool name {self.name!r} must match {NAME.pattern}")

    def spec(self) -> dict:
        """The tool in OpenAI function format."""
        return {"type": "function", "function": {"name": self.name, "description": self.description,
                                                 "parameters": self.parameters}}


@dataclass
class ToolCall:
    """One call to a tool other than `computer`, in a `Plan`'s actions."""
    name: str
    args: dict = field(default_factory=dict)

    def describe(self) -> str:
        s = json.dumps(self.args, ensure_ascii=False)
        return f"{self.name}({s[:80] + '...' if len(s) > 80 else s})"


def clip(text: str, max_chars: int) -> str:
    """The start and end of a long output, with how much was cut."""
    if len(text) <= max_chars:
        return text
    half = max_chars // 2
    return f"{text[:half]}\n...({len(text) - 2 * half} characters cut)...\n{text[-half:]}"


TIMED_OUT = "timed out after {s:g} s; do not retry this command; use the screen or a different command"
_TIMEOUT_EXIT = re.compile(r"\[exit (?:timeout[^\]]*|124)\]\s*$")


def timed_out(out: str) -> bool:
    """A shell result whose command ran out of time: local_shell's "[exit timeout ...]", GNU timeout's 124."""
    return bool(_TIMEOUT_EXIT.search(str(out)))


def timeout_note(out: str, timeout_s: float) -> str:
    """`out` with TIMED_OUT just before its exit line when the command ran out of time."""
    m = _TIMEOUT_EXIT.search(out)
    if not m:
        return out
    head = out[:m.start()].rstrip()
    return f"{head}\n{TIMED_OUT.format(s=timeout_s)}\n{out[m.start():]}".lstrip("\n")


def _stdout(out: Any) -> str:
    """What a sandbox's run(cmd) returned (a result with .stdout, bytes or text) as text."""
    out = getattr(out, "stdout", out)
    return out.decode(errors="replace") if isinstance(out, (bytes, bytearray)) else str(out or "")


def wrap_command(cmd: str, timeout_s: float) -> str:
    """A command for a remote Linux shell: bash if it is there, stderr folded in, bounded by `timeout`, exit code last.
    The wrapper itself exits 0, so shells that raise on a failed command (E2B) return the output instead."""
    return (f"S=$(command -v bash || echo sh); timeout {max(1, int(timeout_s))} $S -c {shlex.quote(cmd)} 2>&1; "
            'echo "[exit $?]"')


_APP_DIRS: list[str] | None = None


def app_path_dirs(keys: Callable[[], Any] | None = None) -> list[str]:
    """The folders of the programs Windows has registered by name (the App Paths registry keys: msedge.exe,
    chrome.exe, winword.exe...). `Start-Process msedge` finds a program that way, but only after PowerShell has
    spent about 12 s looking elsewhere; with its folder on PATH it starts at once. `keys`: for tests, something that
    yields each entry's (default value, Path value)."""
    global _APP_DIRS
    if keys is None and _APP_DIRS is not None:
        return _APP_DIRS
    import ntpath                    # Windows paths, whatever this is tested on
    found: list[str] = []

    def registered():
        import winreg
        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            try:
                root = winreg.OpenKey(hive, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths")
            except OSError:
                continue
            with root:
                for i in range(winreg.QueryInfoKey(root)[0]):
                    try:
                        with winreg.OpenKey(root, winreg.EnumKey(root, i)) as k:
                            def value(name):
                                try:
                                    return winreg.QueryValueEx(k, name)[0]
                                except OSError:
                                    return None
                            yield value(""), value("Path")
                    except OSError:
                        continue
    try:
        for exe, folder in (keys or registered)():
            for d in (ntpath.dirname(os.path.expandvars(str(exe)).strip('"')) if exe else "",
                      *[x for x in os.path.expandvars(str(folder or "")).split(";")]):
                d = d.strip().strip('"').rstrip("\\")
                if d and d not in found:
                    found.append(d)
    except Exception:  # noqa: BLE001 - a registry that cannot be read leaves PATH as it is
        pass
    if keys is None:
        _APP_DIRS = found
    return found


def local_shell(cmd: str, timeout_s: float = 30.0) -> str:
    """Run `cmd` on this computer and return its output once the command itself has ended. A program the command
    only started (`Start-Process msedge ...`, `open -a ...`, `server &`) keeps running and is not waited for: the
    output goes to a file, not a pipe that every program started from the command would hold open. On timeout the
    whole process group is killed, background children included."""
    import tempfile
    unix = sys.platform != "win32"
    with tempfile.TemporaryFile() as log:
        if unix:
            p = subprocess.Popen(cmd, shell=True, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                 start_new_session=True, executable="/bin/bash" if os.path.exists("/bin/bash") else None)
        else:   # Windows: PowerShell (what its files, settings and apps are scripted in), with no console window
            env = dict(os.environ)      # programs registered by name start at once (see app_path_dirs)
            have = {x.rstrip("\\").lower() for x in env.get("PATH", "").split(";")}
            extra = [d for d in app_path_dirs() if d.lower() not in have]
            if extra:
                env["PATH"] = ";".join([env.get("PATH", "")] + extra)
            p = subprocess.Popen(["powershell", "-NoProfile", "-NonInteractive", "-Command", cmd], stdout=log,
                                 stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=env,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            p.wait(timeout=timeout_s)
            code: Any = p.returncode
        except subprocess.TimeoutExpired:
            if unix:
                os.killpg(p.pid, signal.SIGKILL)
            else:       # the whole tree: a program PowerShell started keeps running when only PowerShell is killed
                try:
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True, timeout=10)
                except (OSError, subprocess.SubprocessError):
                    pass
                p.kill()
            p.wait()
            code = f"timeout after {timeout_s:g} s"
        log.seek(0)
        out = log.read()
    return f"{(out or b'').decode(errors='replace')}[exit {code}]"


def bash(target: Union["Env", Callable[[str], Any], None] = None, *, timeout_s: float = 30.0, max_chars: int = 4000,
         name: str = "bash", max_timeout_s: float | None = None) -> Tool:
    """A shell tool. `target`: an `Env` (runs in that desktop's shell: E2B, `attach(shell=...)`, `--sandbox docker`,
    `legato.local()`), a Linux `run(cmd) -> output` function, or None for this computer (bash; PowerShell on
    Windows). With `max_timeout_s`, a call may give its own `timeout_s` (default `timeout_s`, at most that)."""
    run: Callable[[str, float], str]
    if target is None:
        run = local_shell
    elif callable(getattr(target, "shell", None)):
        run = target.shell                        # type: ignore[union-attr]
    elif callable(target):
        user = target
        run = lambda cmd, t: _stdout(user(wrap_command(cmd, t)))  # noqa: E731
    else:
        raise TypeError("bash(env), bash(run) or bash() for this computer; this desktop has no shell")
    windows = run is local_shell and sys.platform == "win32"      # this computer, also as bash(legato.local())

    def handler(args: dict) -> str:
        cmd = args.get("command")
        if not isinstance(cmd, str) or not cmd.strip():
            return "error: give a command"
        t = timeout_s
        if max_timeout_s is not None and isinstance(args.get("timeout_s"), (int, float)):
            t = min(max(float(args["timeout_s"]), 1.0), max_timeout_s)
        return clip(timeout_note(run(cmd, t), t), max_chars)

    props: dict = {"command": {"type": "string", "description": "The shell command"}}
    if max_timeout_s is not None:
        props["timeout_s"] = {"type": "number", "description": f"seconds before it is stopped: default {timeout_s:g}, "
                                                               f"at most {max_timeout_s:g}; ask for more only when a "
                                                               "command is known to be slow"}
    return Tool(name, POWERSHELL_HINT if windows else BASH_HINT,
                {"type": "object", "required": ["command"], "properties": props},
                handler, runs="PowerShell" if windows else "bash")


APPLESCRIPT_HINT = ("Run AppleScript to read or change an app's data (Calendar, Reminders, Notes, Contacts, Mail, Music, "
                    "Finder and other scriptable apps). The script is compiled against the app's dictionary first and "
                    "does not run if it does not compile. On an error you also get the app's real classes, properties "
                    "and commands: use those names. Give `check`, a read-only script that reads back what you changed, "
                    "and read its output before you say done. After two failed scripts for one app in a task, scripts "
                    "for it are refused: use the screen for that app.")
APP_DIRS = ("/System/Applications", "/Applications", "/System/Applications/Utilities", "/System/Library/CoreServices")
_TELL = re.compile(r'\btell\s+(?:application|app)\s+"([^"]+)"', re.I)
_EXIT = re.compile(r"\[exit (-?\d+|timeout[^\]]*)\]\s*$")


def _exit_of(out: str) -> tuple[str, str]:
    """(output without the exit line, exit code as text) of a shell result."""
    m = _EXIT.search(out)
    return (out[:m.start()].rstrip(), m.group(1)) if m else (out, "?")


def dictionary_summary(sdef_xml: str, max_chars: int = 3000) -> str:
    """The app-specific part of a scripting dictionary (`sdef App.app`): its classes with their properties and
    elements, and its commands with their parameters. The Standard and Text suites are left out."""
    import xml.etree.ElementTree as ET
    try:
        root = ET.fromstring(sdef_xml)
    except ET.ParseError:
        return ""
    lines = []
    for suite in root.iter("suite"):
        if suite.get("name", "") in ("Standard Suite", "Text Suite", "Type Definitions"):
            continue
        for c in list(suite.iter("class")) + list(suite.iter("class-extension")):
            name = c.get("name") or f"(more of {c.get('extends')})"
            props = [p.get("name") for p in c.iter("property") if p.get("name")]
            elems = [e.get("type") for e in c.iter("element") if e.get("type")]
            bits = []
            if props:
                bits.append("properties: " + ", ".join(props))
            if elems:
                bits.append("elements: " + ", ".join(elems))
            lines.append(f"class {name}" + (f" ({'; '.join(bits)})" if bits else ""))
        for cmd in suite.iter("command"):
            params = [q.get("name") for q in cmd.iter("parameter") if q.get("name")]
            lines.append(f"command {cmd.get('name')}" + (f" ({', '.join(params)})" if params else ""))
    return clip("\n".join(lines), max_chars)


def applescript(target: Union["Env", Callable[[str], Any], None] = None, *, timeout_s: float = 30.0,
                max_chars: int = 4000, max_failures: int = 2, name: str = "applescript") -> Tool:
    """AppleScript, checked: compiled first (osacompile; nothing runs if it does not compile), the app's dictionary
    with any error, an optional read-only `check` run after, and no more scripts for an app after `max_failures`
    failed ones in this tool's life (one task). macOS only; `target` as for bash()."""
    if target is None:
        run = local_shell
    elif callable(getattr(target, "shell", None)):
        run = target.shell                        # type: ignore[union-attr]
    else:
        raise TypeError("applescript(env) or applescript() for this computer (macOS)")
    failures: dict[str, int] = {}
    summaries: dict[str, str] = {}

    def write(script: str, directory: str, tag: str) -> tuple[str, str]:
        path = f"{directory}/legato-{tag}.applescript"
        # as base64, which no shell reads anything into: in a heredoc, a script with the closing word on a line of
        # its own ended the heredoc there and ran the lines after it as shell commands
        data = base64.b64encode(script.encode("utf-8")).decode("ascii")
        return path, f"printf %s {shlex.quote(data)} | base64 --decode > {shlex.quote(path)} && "

    def summary(app: str) -> str:
        if app not in summaries:
            paths = " ".join(shlex.quote(f"{d}/{app}.app") for d in APP_DIRS)
            out, code = _exit_of(run(f'for p in {paths}; do [ -d "$p" ] && {{ sdef "$p"; exit 0; }}; done; exit 1',
                                     timeout_s))
            summaries[app] = dictionary_summary(out) if code == "0" else ""
        s = summaries[app]
        return f"\n\n{app}'s dictionary:\n{s}" if s else ""

    def failed(apps: list[str], text: str) -> str:
        for a in apps or ["?"]:
            failures[a] = failures.get(a, 0) + 1
        return clip(text + "".join(summary(a) for a in apps), max_chars)

    def handler(args: dict) -> str:
        script = args.get("script")
        if not isinstance(script, str) or not script.strip():
            return "error: give a script"
        apps = list(dict.fromkeys(_TELL.findall(script)))
        out_of = [a for a in apps if failures.get(a, 0) >= max_failures]
        if out_of:
            return (f"not run: AppleScript for {out_of[0]} already failed {max_failures} times in this task. "
                    "Use the screen for that app.")
        directory = f"/tmp/legato-as-{uuid.uuid4().hex}"
        _, code = _exit_of(run(f"mkdir -m 700 {directory}", timeout_s))
        if code != "0":
            return "error: could not create a private AppleScript directory"
        try:
            path, cmd = write(script, directory, "main")
            out, code = _exit_of(run(cmd + f"osacompile -o {shlex.quote(path + '.scpt')} {shlex.quote(path)}", timeout_s))
            if code != "0":
                return failed(apps, f"did not compile, so nothing ran:\n{out}")
            out, code = _exit_of(run(f"osascript {shlex.quote(path + '.scpt')}", timeout_s))
            if code.startswith("timeout") or code == "124":
                return failed(apps, f"compiled, then failed when it ran ({TIMED_OUT.format(s=timeout_s)}):\n{out}")
            if code != "0":
                return failed(apps, f"compiled, then failed when it ran (exit {code}):\n{out}")
            text = f"ran (exit 0). Result:\n{out or '(nothing)'}"
            check = args.get("check")
            if isinstance(check, str) and check.strip():
                cpath, ccmd = write(check, directory, "check")
                cout, ccode = _exit_of(run(ccmd + f"osascript {shlex.quote(cpath)}", timeout_s))
                text += f"\n\ncheck (exit {ccode}):\n{cout or '(nothing)'}"
            return clip(text, max_chars)
        finally:
            run(f"rm -rf {directory}", timeout_s)

    return Tool(name, APPLESCRIPT_HINT, {"type": "object", "required": ["script"], "properties": {
        "script": {"type": "string", "description": "The AppleScript to run"},
        "check": {"type": "string", "description": "A read-only AppleScript that reads back what the script changed"}}},
        handler)


# ------------------------------------------------------------ the Mac app's shell and AppleScript: what can't be
# undone waits for a yes
SHELL_HINT = ("Run a shell command on this Mac (bash) and get its output and exit code. It is often much faster than "
              "the screen: open an app with `open -a \"Name\"`, a website with `open https://...`, an app's own link "
              "(`open \"spotify:search:...\"`), read, make or move files. AppleScript goes through the applescript "
              "tool, not osascript here. Commands that delete or "
              "overwrite, send something off this Mac, quit apps, change system settings or read private data wait "
              "for the person's yes; everything else runs at once. Never read passwords, keys or private files.")

_SCHEME = re.compile(r"^[A-Za-z][\w+.-]*:")


def opened_app(cmd: str) -> dict | None:
    """The app the last `open` in `cmd` brings up, as the app's focus request takes it: {"app": name} for -a,
    {"bundle": id} for -b, {"url": link} for a link (its app). None for none, or for open -g / -j (kept in the
    background on purpose)."""
    try:
        lex = shlex.shlex(cmd, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        words = list(lex)
    except ValueError:
        return None
    found, i = None, 0
    while i < len(words):
        if words[i] == "open" and (i == 0 or words[i - 1] in {"&&", ";", "||", "|", "&", "(", "then", "do"}):
            target, background, j = None, False, i + 1
            while j < len(words) and words[j] not in {"&&", ";", "||", "|", "&", ")"}:
                w = words[j]
                if w == "--args":
                    break
                if w in ("-a", "-b") and j + 1 < len(words):
                    target = {"app" if w == "-a" else "bundle": words[j + 1]}
                    j += 2
                    continue
                if w.startswith("-") and not w.startswith("--"):
                    background = background or any(f in w[1:] for f in "gj")
                elif target is None and _SCHEME.match(w):
                    target = {"url": w}
                j += 1
            found = None if background else (target or found)
            i = j
        else:
            i += 1
    return found


_OSASCRIPT = re.compile(r"(?:^|[\s;&|(`$'\"])(?:/usr/bin/)?osascript\b")   # also inside sh -c "osascript ..."


def shell_tool(ask: Callable[[str], bool], timeout_s: float = 30.0, max_chars: int = 4000,
               focus: Callable[[dict], Any] | None = None, run: Callable[[str, float], str] | None = None) -> Tool:
    """The `bash` tool on this Mac. `ask(question) -> bool` gets the person's yes for what command_risk() flags; a no
    goes back to the model as the tool's result. `focus(target)` brings an app the command opened to the front: macOS
    leaves an app that was already running behind when a background process opens it (Messages on 17 Nov).
    `run(cmd, timeout_s)` runs a command (default: local_shell)."""
    run = run or local_shell

    def handler(args: dict) -> str:
        cmd = args.get("command")
        if not isinstance(cmd, str) or not cmd.strip():
            return "error: give a command"
        if _OSASCRIPT.search(cmd):                # one way to AppleScript: the checked tool, with its limits
            return ("not run: use the applescript tool for AppleScript (it is checked against the app's dictionary "
                    "first), or do this on the screen.")
        why = command_risk(cmd)
        if why and not ask(f"run this command, which {why}: {cmd}"):
            return "not run: the person said no to this command. Respect that decision across tools. Continue only with independent steps, or call fail."
        out = run(cmd, timeout_s)
        target = opened_app(cmd) if focus is not None and out.rstrip().endswith("[exit 0]") else None
        if target:
            try:
                focus(target)
            except Exception:  # noqa: BLE001 - the command ran; the screenshot shows where things are
                pass
        return clip(timeout_note(out, timeout_s), max_chars)
    return Tool("bash", SHELL_HINT, {"type": "object", "required": ["command"],
                                     "properties": {"command": {"type": "string", "description": "The shell command"}}},
                handler)


# AppleScript is for any app with a scripting dictionary. Until 28 Nov it was limited to Calendar, Reminders, Notes,
# Finder and System Events, where scripts had worked for Qwen3.8-27B (164 scripts; calendar-week 6 of 8 scripted
# against 2 of 10 on the screen). The limit is replaced by guards that hold for any app: a script that sends,
# deletes, quits, spends or types for you waits for a yes (command_risk), a script that reads through every item of
# the person's data is refused (_TROLL: on a real Mac, runs read every Messages chat to work out "text my partner"),
# and after two failed scripts for one app the tool refuses that app, so the model uses the screen (Contacts failed
# first try in 13 of 16 episodes). SCRIPT_APPS is kept for callers that want the old limit: applescript_tool(apps=...).
SCRIPT_APPS = ("Calendar", "Reminders", "Notes", "Finder", "System Events")
# reading every item of the person's data, with no `whose` to name one: searching, not doing
_TROLL = re.compile(r"\bevery\s+(?:notes?|chats?|messages?|persons?|people|accounts?|buddy|buddies|participants?)\b"
                    r"(?![^\n]*\bwhose\b)", re.I)
APPLESCRIPT_APP_HINT = (
    "Run AppleScript, compiled against the app's dictionary before it runs, for one step that creates or changes "
    "something the task names, in any app with a scripting dictionary (for example Calendar, Reminders, Notes, Finder, "
    "System Events, Numbers, Keynote, Excel or PowerPoint). One script for the whole step, with `check`: a read-only "
    "script that reads back what changed. Build dates from parts (set year, month, day and hours of (current date)). "
    "Not to search or list the person's notes, chats, contacts or events to work out what the task means (look at the "
    "screen), and not for what one or two clicks on the screen would do. A script that sends, deletes, quits an app, "
    "spends money or types for you waits for the person's yes. On an error you get the app's real terms; after two "
    "failed scripts for an app, use the screen for it.")


def _script_apps(script: str) -> list[str]:
    return list(dict.fromkeys(re.findall(r'\btell\s+(?:application|app)\s+(?:id\s+)?"([^"]+)"', script, re.I)))


def _unescape(script: str) -> str:
    """A script sent JSON-escaped twice (`tell application \\"Contacts\\"\\n...`, qwen4-max on 17 Nov) cannot
    compile: undo the extra escaping once."""
    if "\n" not in script and "\\n" in script and '\\"' in script:
        try:
            return json.loads('"' + script.replace('"', '\\"').replace('\\\\"', '\\"') + '"')
        except ValueError:
            pass
    return script


_SCRIPT_QUIT = re.compile(r"\bquit\b", re.I)
_STRING = re.compile(r'"(?:[^"\\]|\\.)*"')


def applescript_tool(ask: Callable[[str], bool], timeout_s: float = 30.0, apps: tuple | None = None,
                     inner: Tool | None = None, quits: bool = False) -> Tool:
    """The checked `applescript` tool (legato.tools.applescript: compiled first, the app's dictionary with any error, a
    read-back, two failures per app then the screen) behind the same guard as the shell: a script that deletes,
    sends, quits an app or presses keys in other apps waits for the person's yes (command_risk reads it as osascript).
    Any scriptable app, unless `apps` names the only ones allowed (SCRIPT_APPS was the old limit); never for reading
    through the person's data. Measured with the old limit: app-data tasks 164 -> 89 s, passes held. `inner` is the
    tool that runs a script (default: applescript(timeout_s=timeout_s)). quits: there is a quit_apps tool, so a script
    that quits is sent there (a quit waits on a save panel until the timeout)."""
    inner = inner or applescript(timeout_s=timeout_s)
    allowed = {a.lower() for a in apps} if apps is not None else None

    def handler(args: dict) -> str:
        args = dict(args)
        for key in ("script", "check"):
            script = args.get(key)
            if not isinstance(script, str) or not script.strip():
                continue
            script = _unescape(script)
            args[key] = script
            other = [a for a in _script_apps(script) if a.lower() not in allowed] if allowed is not None else []
            if other:
                return (f"not run: AppleScript here is only for {', '.join(apps or ())}. Do this in {other[0]} on the "
                        "screen, or with the shell (open -a, an app's link).")
            if quits and _SCRIPT_QUIT.search(_STRING.sub('""', script)):
                return ("not run: quit apps with the quit_apps tool. It asks the person once and never waits on a "
                        "save panel.")
            if _TROLL.search(script):
                return ("not run: this script reads through every item of the person's data. Scripts here only "
                        "create or change an item the task names. To find something, look at the screen.")
            why = command_risk(f"osascript -e {shlex.quote(script)}")
            if why and key == "check":
                return f"not run: the read-back check {why}. Use a read-only check."
            if why and not ask(f"run this AppleScript, which {why}: {script}"):
                return "not run: the person said no to this script. Respect that decision across tools. Continue only with independent steps, or call fail."
        return inner.handler(args)
    return Tool(inner.name, APPLESCRIPT_APP_HINT, inner.parameters, handler)


__all__ = ["TIMED_OUT", "Tool", "ToolCall", "applescript", "applescript_tool", "bash", "clip", "dictionary_summary",
           "local_shell", "shell_tool", "timed_out", "timeout_note", "wrap_command"]

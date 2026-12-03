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

if TYPE_CHECKING:
    from legato.env import Env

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
        from legato.env import _stdout            # here, not at the top: legato.env imports this module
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


__all__ = ["TIMED_OUT", "Tool", "ToolCall", "applescript", "bash", "clip", "dictionary_summary", "local_shell",
           "timed_out", "timeout_note", "wrap_command"]

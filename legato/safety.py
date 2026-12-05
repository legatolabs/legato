"""Safety for `legato.local()`, where the agent has the person's real mouse, keyboard, files and accounts.

- `permissions()`: whether macOS lets this process post input (Accessibility) and capture the screen (Screen
  Recording), and what to change in System Settings when it does not. It only reads: nothing is requested or shown.
- `Stopped`: the person stopped the agent (the mouse in a corner of the screen, or Escape held down).
- `risky(...)` and `Denied`: the short list of actions that need the person's yes before they run.
- `command_risk(cmd)`: why a command for this computer's shell waits for a yes (the Mac app's shell and AppleScript
  tools, `legato.tools.shell_tool` and `applescript_tool`, use it); `shell_risk(cmd)` adds the typed-command rules
  for PowerShell and is what the MCP server's shell and the "planner" preset's shell check.

The list covers what can be read from the action itself: key combinations and typed shell commands. A click is a
pair of coordinates, so a click on a Delete, Send or Buy button is not caught, nor is a menu item, a drag to the
Trash, or a command hidden behind an alias or a script. Use a spare account or a VM for anything those could hurt.
"""
from __future__ import annotations

import os
import re
import shlex
import sys
from typing import Callable

Confirm = Callable[[str], bool]


class Stopped(Exception):
    """The person stopped the agent. `Harness.run` ends the run with `stopped=True`."""


class NeedsYes(Stopped):
    """A risky action needed a yes and there was nobody to ask: the run ends there, with the action in `error`."""


class Denied(Exception):
    """The person did not allow an action, so it was not run. `Harness.run` tells the model and carries on."""


class Unavailable(Denied):
    """The desktop can't do this action (background mode can't drag, for one), so it was not run. Handled like
    `Denied`, with its own words to the model."""


# ------------------------------------------------------------ what needs a yes
_NAMES = {"super": "command", "cmd": "command", "win": "command", "meta": "command", "control": "ctrl",
          "option": "alt", "return": "enter", "kp_enter": "enter", "del": "delete"}

# (keys that must all be in the combination, what it does). Any extra modifier still matches: cmd+shift+Delete
# empties the Trash and cmd+shift+q logs out.
KEY_RULES: list[tuple[frozenset, str]] = [
    (frozenset({"command", "delete"}), "moves the selection to the Trash, or empties it"),
    (frozenset({"command", "backspace"}), "moves the selection to the Trash, or empties it"),
    (frozenset({"command", "q"}), "quits the app, or logs out"),
    (frozenset({"ctrl", "q"}), "quits the app"),
    (frozenset({"alt", "f4"}), "closes the app"),
    (frozenset({"shift", "delete"}), "deletes without the Recycle Bin"),
    (frozenset({"ctrl", "alt", "delete"}), "opens the system's sign-out screen"),
]

# Shell commands that delete, overwrite or run with more rights, matched anywhere in a typed line.
TEXT_RULES: list[tuple[re.Pattern, str]] = [(re.compile(p), why) for p, why in [
    (r"\b(rm|rmdir|unlink|shred|srm)\s+\S", "deletes files"),
    (r"\bfind\b.*\s-delete\b", "deletes files"),
    (r"\b(sudo|doas)\b", "runs a command as administrator"),
    (r"\bmkfs(\.\w+)?\b|\bdiskutil\s+(erase|zero|secureErase|partitionDisk|apfs\s+delete)\w*|\bdd\b.*\bof=",
     "erases or overwrites a disk"),
    (r"\bgit\s+push\b.*(\s--force\S*|\s-\w*f\w*\b|\s--delete\b|\s--mirror\b|\s\+\S)", "overwrites or deletes a remote branch"),
    (r"\bgit\s+reset\b.*\s--hard\b|\bgit\s+clean\b.*\s-\w*f", "discards local changes"),
    (r"\btruncate\s+\S", "overwrites a file"),
    (r"\|\s*(sudo\s+)?(ba|z|da|fi)?sh\b", "runs a downloaded script"),
    # Windows: PowerShell and cmd (their names are not case-sensitive)
    # at the start of a command (a line, after ; & | ( or after cmd /c and powershell -Command), so that "del" or "rd"
    # as words in typed prose do not ask
    (r"(?i)(^|[;&|(]|/c\s+\"?|-c(ommand)?\s+[\"']?)\s*(remove-item|ri|del|erase|rd|rmdir|remove-itemproperty|clear-content)\s+\S"
     r"|\bclear-recyclebin\b", "deletes files"),
    (r"(?i)\bformat(\.com)?\s+[a-z]:|\b(clear-disk|format-volume|remove-partition)\b", "erases or overwrites a disk"),
    (r"(?i)\breg(\.exe)?\s+delete\b", "deletes registry keys"),
    (r"(?i)\b(stop-computer|restart-computer|shutdown(\.exe)?\s+[/-][srhp])\b", "shuts down or restarts the computer"),
    (r"(?i)\b(iwr|irm|invoke-webrequest|invoke-restmethod|curl|wget)\b.*\|\s*(iex|invoke-expression)\b|\biex\s*\(", "runs a downloaded script"),
    (r"(?i)\bstart-process\b.*-verb\s+runas\b|\brunas(\.exe)?\s+/", "runs a command as administrator"),
]]


# `> path`: asked about as an overwrite, unless the path is plainly a file that is not there yet (new_file)
_REDIRECT = re.compile(r"(^|\s)>\s*(?=[\w~./$%\"'])(\"[^\"]*\"|'[^']*'|\S+)")
# output thrown away or shown, never a file: `cmd >/dev/null 2>&1 &` is how a program is started in the background
_SINKS = {"/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty", "nul", "$null"}
_VAR = re.compile(r"(?i)\$env:(\w+)|\$\{(\w+)\}|\$(\w+)|%(\w+)%")
_PRIVATE = ("appdata", "library")       # with dot folders: where programs that start by themselves are kept

ENTER = "enter"


def new_file(target: str) -> bool:
    """Is `target`, as written after a `>`, a file under the home folder that does not exist yet? Then the redirect
    creates a file and overwrites nothing. True only when that can be told from the text: a full path (~, $HOME,
    $env:USERPROFILE and %USERPROFILE% are filled in), with no other variable, pattern or `..` in it, outside dot
    folders, AppData and Library. A relative path is not known (the shell's folder is not), so it is still asked."""
    path = target.strip("\"'")
    if target[:1] == "'" and re.search(r"[$%]", path):         # single quotes: the shell fills nothing in
        return False
    try:
        path = _VAR.sub(lambda m: os.environ[next(g for g in m.groups() if g)], path)
    except KeyError:
        return False
    if path[:2] in ("~/", "~\\"):
        path = os.path.expanduser("~") + path[1:]
    if os.sep == "\\":
        path = path.replace("/", "\\")
    elif "\\" in path:
        return False
    if not os.path.isabs(path) or re.search(r"[$%*?\[\]`\"'<>|;&()]|\.\.", path):
        return False
    home, full = (os.path.normcase(os.path.realpath(p)) for p in (os.path.expanduser("~"), path))
    inside = full[len(home):].split(os.sep)                   # "", then each folder, then the file
    return (full.startswith(home + os.sep) and not any(p.startswith(".") or p.lower() in _PRIVATE or ":" in p for p in inside)
            and os.path.isdir(os.path.dirname(full)) and not os.path.lexists(full))


def keys_risk(names: list[str]) -> str | None:
    """Why the key combination `names` (one chord, e.g. ["command", "shift", "delete"]) needs a yes, or None."""
    have = {_NAMES.get(n.lower(), n.lower()) for n in names}
    for need, why in KEY_RULES:
        if need <= have:
            return why
    return None


def text_risk(text: str) -> str | None:
    """Why running `text` as a shell command needs a yes, or None."""
    for line in text.splitlines():
        for pat, why in TEXT_RULES:
            if pat.search(line):
                return why
        if any(not new_file(m.group(2)) and m.group(2).strip("\"'").lower() not in _SINKS
               for m in _REDIRECT.finditer(line)):
            return "overwrites a file"
    return None


def is_select_all(names: list[str]) -> bool:
    """cmd+A or ctrl+A: everything in the window is selected."""
    have = {_NAMES.get(n.lower(), n.lower()) for n in names}
    return "a" in have and bool(have & {"command", "ctrl"}) and have <= {"a", "command", "ctrl"}


def is_delete(names: list[str]) -> bool:
    """Delete or Backspace alone (with or without Shift): removes what is selected."""
    have = {_NAMES.get(n.lower(), n.lower()) for n in names}
    return bool(have & {"delete", "backspace"}) and have <= {"delete", "backspace", "shift"}


def is_enter(names: list[str]) -> bool:
    return [_NAMES.get(n.lower(), n.lower()) for n in names] == [ENTER]


# ------------------------------------------------------------ commands for this computer's shell
_ASK_PROGRAMS = {
    "deletes files": {"rm", "srm", "shred", "unlink"},
    "can't be undone": {"dd", "truncate", "diskutil", "newfs_apfs", "asr", "tmutil"},
    "stops running apps, and their unsaved work": {"kill", "killall", "pkill"},
    "changes system settings": {"sudo", "su", "launchctl", "systemsetup", "networksetup", "pmset", "scutil", "csrutil",
                                "spctl", "tccutil", "dscl", "sysadminctl", "shutdown", "reboot", "halt", "crontab",
                                "chown", "chflags", "nvram", "fdesetup", "security"},
    "sends something off this Mac": {"scp", "sftp", "ftp", "ssh", "nc", "ncat", "telnet", "mail", "mailx", "sendmail",
                                     "gh", "aws", "gcloud", "az", "kubectl", "terraform", "vercel", "heroku"},
    "installs software": {"brew", "pip", "pip3", "npm", "npx", "gem", "cargo", "port", "softwareupdate", "installer"},
    "runs code it can't show": {"eval"},
}
_PRIVATE_DATA = re.compile(r"\.ssh\b|\.aws\b|\.gnupg|\.netrc|keychains?\b|\.env\b|id_rsa|id_ed25519|credentials|"
                           r"cookies|login data|\.kube\b|\.docker/config|passwords?\b|\.pem\b|\.p12\b", re.I)
_RUNS_HIDDEN = re.compile(r"\|\s*(?:sudo\s+)?(?:sh|bash|zsh|dash|python3?|perl|ruby|node)\b|base64\s+(?:-d|-D|--decode)"
                          r"|xxd\s+-r")
# commands inside a command: `...` and $(...), and what sh/bash/zsh -c runs (checked like the outer command)
_INNER = re.compile(r"`([^`]*)`|\$\(([^()]*)\)")
_SHELL_C = re.compile(r"(?:^|[\s;&|(`'\"])(?:/bin/|/usr/bin/)?(?:sh|bash|zsh|dash|ksh|fish)\s+(?:-\w+\s+)*-\w*c\w*\s+"
                      r"(?:'([^']*)'|\"((?:[^\"\\]|\\.)*)\"|(\S+))")
# a program written inline (python3 -c "...", node -e "...") that deletes, writes, runs programs or uses the network
_INLINE = re.compile(r"(?:^|[\s;&|(`'\"])(?:python3?|perl|ruby|node|php)\s+(?:-\w+\s+)*-[ce]\b", re.I)
_INLINE_RISK = re.compile(r"remove|unlink|rmtree|rmdir|truncate|subprocess|\bsystem\s*\(|popen|\bexec|\beval|spawn|"
                          r"open\s*\([^)]*['\"][wax+]|write|urllib|requests|socket|http|fetch|child_process|\bfs\.|"
                          r"\brm(?:Sync)?\s*\(|require\s*\(\s*['\"](?:node:)?fs\b", re.I)
# a shell or interpreter reading a download straight in: sh <(curl ...)
_FETCH_RUN = re.compile(r"(?:^|[\s;&|(])(?:\S*/)?(?:sh|bash|zsh|dash|ksh|source|\.|python3?|perl|ruby|node)\s+(?:-\w+\s+)*"
                        r"<\(\s*(?:curl|wget)\b")
_RUNNERS = {"sh", "bash", "zsh", "dash", "ksh", "fish", "source", ".", "python", "python3", "perl", "ruby", "node", "php"}
# the environment's secrets, which a command's output would carry to the model's provider
# bare `set` prints the environment; `set x to ...` is AppleScript's everyday assignment (and `set -e` a shell option)
_SECRET_ENV = re.compile(r"(?:^|[\s;&|(`'\"])(?:(?:printenv|export\s+-p)\s*(?:$|[;&|)`'\"]|\s\w)|set\s*(?:$|[;&|)`]))"
                         r"|(?:^|[\s;&|(])env\s*(?:$|[;&|)])"
                         r"|\$\{?\w*(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD)\w*\}?", re.I)
_EXECUTABLE = re.compile(r"\.(?:command|sh|tool|pkg|mpkg|workflow|terminal|scpt|scptd)$|\.app/?$", re.I)
_SEPARATORS = {";", "&&", "||", "|", "&", "\n", "(", ")", "$(", "`"}
# AppleScript (or JavaScript for Automation) the model wrote; matched case-insensitively on the script text
_SCRIPT_ASK = [
    (re.compile(r"\bdo shell script\b", re.I), "runs a shell command inside AppleScript"),
    (re.compile(r"\bempty\b", re.I), "empties the Trash"),
    (re.compile(r"\bsend\b", re.I), "sends a message"),
    (re.compile(r"\b(?:quit|shut down|restart|log out)\b", re.I), "quits, and unsaved work may be lost"),
    (re.compile(r"\bsaving\s+no\b", re.I), "closes without saving"),
    (re.compile(r"\b(?:purchase|buy|pay)\b", re.I), "may spend money"),
    (re.compile(r"system events\".*\b(?:keystroke|key code|click)\b", re.I | re.S), "types or clicks for you"),
]
_SCRIPT_DELETE = re.compile(r"\b(?:delete|erase|remove)\b", re.I)
_TELLS = re.compile(r"(?:tell application|Application\()\s*\(?\s*[\"']([^\"']+)[\"']", re.I)


def _tokens(cmd: str) -> list[str]:
    cmd = cmd.replace("\\\n", " ").replace("\n", "\n ; ")      # a line break ends a command (and a # comment), as ; does
    lex = shlex.shlex(cmd, posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    return list(lex)


def _segments(toks: list[str]) -> list[list[str]]:
    out, cur = [], []
    for t in toks:
        if t in _SEPARATORS:
            out.append(cur)
            cur = []
        else:
            cur.append(t)
    out.append(cur)
    return [c for c in out if c]


def _paths(p: str, bases: list[str]) -> list[str]:
    p = os.path.expandvars(os.path.expanduser(p))
    return [p] if os.path.isabs(p) else [os.path.join(b, p) for b in bases]


_STREAMS = ("/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty")


def _overwrites(segs: list[list[str]]) -> bool:
    """Does a segment replace a file that is already there (a `>` redirect, `tee`, `cp` or `mv` onto it)? Paths are
    read against any `cd` before them, the home folder and the engine's folder; best effort."""
    bases = [os.path.expanduser("~"), os.getcwd()]
    exists = lambda p: any(os.path.exists(x) for x in _paths(p, bases))  # noqa: E731
    for seg in segs:
        prog = os.path.basename(seg[0])
        if prog == "cd" and len(seg) > 1:
            bases = _paths(seg[1], bases)[:1] + bases
            continue
        for i, t in enumerate(seg[:-1]):
            if t in (">", ">|", "&>") and seg[i + 1] not in _STREAMS and exists(seg[i + 1]):
                return True
        args = [x for x in seg[1:] if not x.startswith("-")]
        flags = [x for x in seg[1:] if x.startswith("-")]
        if prog == "tee" and not any("a" in f for f in flags) and any(exists(x) for x in args):
            return True
        if prog in ("cp", "mv", "ditto") and len(args) >= 2 and not any(f in ("-n", "-i") for f in flags):
            dest = args[-1]
            for d in _paths(dest, bases):
                if os.path.isdir(d):
                    if any(os.path.exists(os.path.join(d, os.path.basename(src.rstrip("/")))) for src in args[:-1]):
                        return True
                elif os.path.exists(d):
                    return True
    return False


def _git_words(seg: list[str]) -> list[str]:
    """`git` and what follows its global options (`git -C ~/proj -c x=y restore .` is `git restore .`)."""
    i = 1
    while i < len(seg) and seg[i].startswith("-"):
        i += 2 if seg[i] in ("-C", "-c", "--git-dir", "--work-tree", "--namespace") else 1
    return seg[:1] + seg[i:]


def _only_unstages(seg: list[str]) -> bool:
    """`git restore --staged` leaves the working files alone; plain `git restore` (or with --worktree) discards edits."""
    return bool({"--staged", "-S"} & set(seg)) and not {"--worktree", "-W"} & set(seg)


def _runs_one_of(seg: list[str], got: set[str]) -> bool:
    """Does this shell or interpreter run one of `got`? Its options and their values can name code (`node -r a.js`,
    `python3 -W ignore a.py`); its script, the first argument that looks like a file, ends them, and what follows
    is the script's input (`node validate.js data.json`), as is all that follows `python3 -m module`."""
    for t in seg[1:]:
        if os.path.basename(t) in got:
            return True
        if t == "-m" and os.path.basename(seg[0]).startswith("python") or not t.startswith("-") and ("." in t or "/" in t):
            return False
    return False


def _runs_a_download(segs: list[list[str]]) -> bool:
    """Does a segment run a file an earlier `curl -o`/`wget -O` wrote (`sh a.sh`, `./a.sh`, `source a.sh`)?"""
    got: set[str] = set()
    for seg in segs:
        prog = os.path.basename(seg[0])
        if prog in ("curl", "wget"):
            short, long = ("o", "--output") if prog == "curl" else ("O", "--output-document")
            for i, t in enumerate(seg[1:], 1):
                if t == long and i + 1 < len(seg):
                    got.add(os.path.basename(seg[i + 1]))
                elif t.startswith(long + "="):
                    got.add(os.path.basename(t.split("=", 1)[1]))
                elif t.startswith("-") and not t.startswith("--") and short in t:     # -o a.sh, -sSLo a.sh, -oa.sh
                    rest = t[t.index(short) + 1:]
                    if rest or i + 1 < len(seg):
                        got.add(os.path.basename(rest or seg[i + 1]))
        elif got and (prog in got or prog in _RUNNERS and _runs_one_of(seg, got)):
            return True
    return False


def _sends_a_method(t: str, nxt: str) -> bool:
    """Is `t` (followed by `nxt`) curl's -X/--request, or wget's --method, with a method other than GET or HEAD?"""
    for flag in ("--request", "--method", "-X"):
        if t == flag:
            method = nxt
        elif t.startswith(flag + "=") or flag == "-X" and t.startswith("-X"):
            method = t[len(flag):].lstrip("=")
        else:
            continue
        return method.upper() not in ("GET", "HEAD")
    return False


def command_risk(cmd: str, skip: frozenset[str] = frozenset()) -> str | None:
    """Why `cmd` waits for the person's yes, or None to run it at once. It asks when the command may not be undone
    (deletes, overwrites, empties the Trash, quits apps), sends something off this Mac, changes system settings or
    installs software, reads private data (the output goes to the model's provider), or runs code it can't show.
    `skip`: reasons from _ASK_PROGRAMS (such as "installs software") that don't count.
    A best-effort reading of the text that errs toward asking; the HUD shows every command either way."""
    cmd = cmd.strip()
    if not cmd:
        return "is empty"
    for m in list(_INNER.finditer(cmd)) + list(_SHELL_C.finditer(cmd)):    # bash -c "rm -rf ~/x", `rm -rf ~/x`
        inner = next((g for g in m.groups() if g), "")
        if inner.strip() and inner.strip() != cmd and (why := command_risk(inner, skip)):
            return why
    if _SECRET_ENV.search(cmd):
        return "reads private data, which would go to the model's provider"
    if _INLINE.search(cmd) and _INLINE_RISK.search(cmd):
        return "runs a program inline that deletes, writes, runs commands or uses the network"
    if _PRIVATE_DATA.search(cmd):
        return "reads private data, which would go to the model's provider"
    if _RUNS_HIDDEN.search(cmd) or _FETCH_RUN.search(cmd):
        return "runs code it can't show"
    try:
        toks = _tokens(cmd)
    except ValueError:
        try:                        # PowerShell's backslash is a path separator (Get-ChildItem C:\), not an escape
            toks = _tokens(cmd.replace("\\", "\\\\"))
        except ValueError:
            return "can't be read"
    segs = _segments(toks)
    if _runs_a_download(segs):
        return "runs code it can't show"
    for seg in segs:
        words = [os.path.basename(t) for t in seg]
        for why, progs in _ASK_PROGRAMS.items():
            if why not in skip and any(w in progs for w in words):
                return why
        prog = words[0]
        if "-delete" in seg or ("-exec" in seg and "rm" in words):
            return "deletes files"
        if prog in ("sed", "perl") and any(t.startswith("-i") or t == "-pi" for t in seg[1:]):
            return "edits a file in place"
        if prog == "chmod" and any(t.startswith("-") and "R" in t for t in seg[1:]):
            return "changes permissions on a whole folder"
        if prog == "defaults" and len(seg) > 1 and seg[1] == "delete":
            return "deletes settings"
        if prog == "git" and len(g := _git_words(seg)) > 1 and (
                g[1] in ("push", "clean") or "--hard" in g or "-D" in g or
                (g[1] in ("checkout", "restore") and "--" in g) or (g[1] == "checkout" and "." in g) or
                (g[1] == "restore" and not _only_unstages(g)) or g[1:3] in (["stash", "drop"], ["stash", "clear"])):
            return "can't be undone in git"
        if prog in ("curl", "wget") and any(t in ("-d", "--data", "--data-binary", "--data-raw", "-F", "--form", "-T",
                                                  "--upload-file", "--post-data", "--post-file") or
                                            t.startswith(("--data", "--json")) or _sends_a_method(t, nxt)
                                            for t, nxt in zip(seg[1:], seg[2:] + [""])):
            return "sends something off this Mac"
        if prog == "rsync" and ("--delete" in seg or any(":" in t and not t.startswith("-") for t in seg[1:])):
            return "sends or deletes files"
        if prog == "open":
            for t in seg[1:]:
                path = os.path.expanduser(t)
                if _EXECUTABLE.search(t.rstrip("/")) and not path.startswith(("/Applications/", "/System/Applications/")):
                    return "runs a program"
        if prog == "osascript":
            script = " ".join(seg[1:])
            for pat, why in _SCRIPT_ASK:
                if pat.search(script):
                    return why
            if _SCRIPT_DELETE.search(script) and {a.lower() for a in _TELLS.findall(script)} - {"finder"}:
                return "deletes something"           # Finder's delete moves to the Trash; other apps' may not
    if _overwrites(segs):
        return "replaces a file that is already there"
    return None


def command_needs_ok(cmd: str) -> bool:
    return command_risk(cmd) is not None


def shell_risk(command: str, skip: frozenset[str] = frozenset()) -> str | None:
    """Why a command for this computer's shell waits for a yes (rm, sudo, a command inside bash -c, an inline
    program that deletes or uses the network, printing a key; PowerShell's Remove-Item and the like), or None.
    command_risk, then the typed-command rules (text_risk) for what it does not read, such as PowerShell."""
    return command_risk(command, skip) or text_risk(command + "\n")


# ------------------------------------------------------------ asking
def ask(description: str) -> bool:
    """The default `confirm`: a yes/no question in the terminal. Anything but y or yes is a no."""
    # the whole question on stderr and flushed, so it shows when stdout is captured or redirected
    print(f"\a\nlegato: the agent wants to {description}\nlegato: allow it? [y/N] ", end="", file=sys.stderr, flush=True)
    said = _read_line(ASK_TIMEOUT_S)
    if said is None:                  # nobody answered: a run must not sit silent for ever on a question nobody sees
        print(f"\nlegato: no answer in {ASK_TIMEOUT_S:g} s: not allowed (--yes allows risky actions: an agent should "
              "ask its user first)", file=sys.stderr, flush=True)
        return False
    return said.strip().lower() in ("y", "yes")


def _read_line(timeout_s: float) -> str | None:
    """One line from the terminal, or None if none came in time. No thread is left reading stdin (one that is still
    blocked there when Python exits crashes the interpreter on Windows)."""
    import time
    end = time.monotonic() + timeout_s
    try:
        if sys.platform == "win32":
            import msvcrt
            out = ""
            while time.monotonic() < end:
                if msvcrt.kbhit():
                    ch = msvcrt.getwche()
                    if ch in "\r\n":
                        print(file=sys.stderr)
                        return out
                    out = out[:-1] if ch == "\b" else out + ch
                else:
                    time.sleep(0.05)
            return None
        import select
        ready, _, _ = select.select([sys.stdin], [], [], timeout_s)
        return sys.stdin.readline() if ready else None
    except (OSError, ValueError, EOFError):
        return ""


ASK_TIMEOUT_S = 120.0


def deny_and_say(description: str) -> bool:
    """For a command line with nobody to ask (its output piped, or run by another program): the risky action is not
    run and the run ENDS there, with one line on stderr saying what it was and how to allow it. Carrying on would
    let the model reach the same end another way that no rule sees (a Delete item in a right-click menu), which is
    what happened when this only refused."""
    print(f"legato: stopped with nobody to ask: the agent wanted to {description}. --yes allows risky actions: an "
          "agent should ask its user first.", file=sys.stderr, flush=True)
    raise NeedsYes(f"stopped before a risky action, with nobody to ask for a yes: {description}")


def deny(description: str) -> bool:
    """A `confirm` that allows nothing risky: for unattended runs on a real computer."""
    return False


def default_confirm(unattended: Confirm | None = None) -> Confirm | None:
    """`confirm="auto"`: ask in the terminal when a person is at one; unattended (a benchmark, a VM, an MCP server,
    CI: stdin is not a terminal) there is nobody to ask, and `unattended` decides: None (the default for
    legato.local and the CLI) holds nothing back, `deny` (legato.run's) refuses. LEGATO_CONFIRM=off turns it off."""
    if os.environ.get("LEGATO_CONFIRM", "").lower() in ("0", "off", "no", "false"):
        return None
    return ask if at_terminal() else unattended


def at_terminal() -> bool:
    """Can a person answer a question on stdin? On Windows an empty stdin (NUL, which a coding agent's shell gives
    its commands) says it is a terminal, so the console itself is asked too."""
    try:
        if sys.stdin is None or not sys.stdin.isatty():
            return False
        if sys.platform == "win32":
            import ctypes
            import msvcrt
            handle = ctypes.c_void_p(msvcrt.get_osfhandle(sys.stdin.fileno()))
            return bool(ctypes.windll.kernel32.GetConsoleMode(handle, ctypes.byref(ctypes.c_uint32())))
        return True
    except (ValueError, OSError, AttributeError):
        return False


# ------------------------------------------------------------ macOS permissions and the Escape key
_lib = None


def _mac():
    """ApplicationServices through ctypes: no pyobjc needed, so `legato doctor` works before the local extra is in."""
    global _lib
    if _lib is None:
        import ctypes
        import ctypes.util
        _lib = ctypes.cdll.LoadLibrary(ctypes.util.find_library("ApplicationServices"))
    return _lib


def _flag(name: str, *args: int) -> bool | None:
    """Call a C function that returns a bool. None when it cannot be called (not macOS, or an older system)."""
    if sys.platform != "darwin":
        return None
    try:
        import ctypes
        f = getattr(_mac(), name)
        f.restype = ctypes.c_bool
        f.argtypes = [ctypes.c_uint32] * len(args)
        return bool(f(*args))
    except Exception:  # noqa: BLE001
        return None


def escape_held() -> bool:
    """Is the Escape key down on the real keyboard right now? (macOS; False elsewhere.)"""
    return bool(_flag("CGEventSourceKeyState", 1, 53))       # kCGEventSourceStateHIDSystemState, kVK_Escape


TERMINALS = {"Apple_Terminal": "Terminal", "iTerm.app": "iTerm", "vscode": "Visual Studio Code", "ghostty": "Ghostty",
             "WarpTerminal": "Warp", "WezTerm": "WezTerm", "kitty": "kitty", "Alacritty": "Alacritty", "Hyper": "Hyper"}
PANE = "x-apple.systempreferences:com.apple.preference.security?Privacy_"


def host_app() -> str:
    """The app macOS asks about: the one that started this Python (the terminal, the editor or the MCP client)."""
    name = TERMINALS.get(os.environ.get("TERM_PROGRAM", ""))
    return name or "the app that started this program (your terminal, editor or MCP client)"


def permissions(flag: Callable[..., bool | None] = _flag) -> dict:
    """{"accessibility": {...}, "screen_recording": {...}} on macOS, {} elsewhere. Each has `ok` (True, False, or None
    when it could not be checked) and, when not ok, `fix`: the System Settings pane and the app to switch on.
    These are the system's own read-only checks: they show no dialog and add nothing to System Settings."""
    if sys.platform != "darwin":
        return {}
    app = host_app()
    post = [flag("AXIsProcessTrusted"), flag("CGPreflightPostEventAccess")]
    acc = True if True in post else False if False in post else None
    rec = flag("CGPreflightScreenCaptureAccess")
    out = {}
    for key, ok, pane, anchor, what in (
            ("accessibility", acc, "Accessibility", "Accessibility", "the agent's clicks and keys are ignored"),
            ("screen_recording", rec, "Screen & System Audio Recording (Screen Recording before macOS 15)", "ScreenCapture",
             "screenshots show only the wallpaper")):
        fix = None
        if ok is False:
            fix = (f"without it {what}. Run: open \"{PANE}{anchor}\" (System Settings → Privacy & Security → "
                   f"{pane}), switch on {app}, then quit and reopen it. If it is not listed, add it with +; a "
                   f"Python started some other way is {sys.executable}")
        elif ok is None:
            fix = f"could not check; if it fails, see System Settings → Privacy & Security → {pane}"
        out[key] = {"ok": ok, "fix": fix}
    return out


def permission_problems(perms: dict | None = None) -> list[str]:
    """One line per permission that is known to be missing."""
    perms = permissions() if perms is None else perms
    return [f"macOS {k.replace('_', ' ')} permission is off: {v['fix']}" for k, v in perms.items() if v["ok"] is False]

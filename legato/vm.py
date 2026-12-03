"""macOS guests on this Mac, for agents that work beside you: each gets a whole desktop of its own, with its own
pointer and keyboard, and your screen is never touched.

    legato vm create                       # once: a macOS guest with Legato in it (name: legato-1)
    legato run "..." --desktop vm          # your model works in a guest that is free, started if it is stopped
    legato mcp --desktop vm:legato-1       # or give that desktop to a coding agent

The guests are Tart VMs (https://tart.run). The agent, the model's key and every model call stay on the host: only
actions, shell commands and screenshots cross to the guest, over SSH on the host-only network Tart gives it, with a
key and a known-hosts file kept beside this guest's settings. A guest you set up yourself (docs/guides/mac-vm.md)
works too: `--desktop vm:ALIAS` takes its SSH alias.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import platform
import queue
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable

from legato import config as cfgmod
from legato import safety
from legato.actions import Action
from legato.env import Capabilities, DesktopError, DesktopStartError, Env, Obs
from legato.mac_vm import GUEST_PYTHON, PROTOCOL, ssh_command

IMAGE = "ghcr.io/cirruslabs/macos-tahoe-base:latest"   # SSH on, a logged-in desktop, screen and input allowed to SSH
USER = "admin"
NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
TART = "Tart is not installed. Install it (https://tart.run/quick-start), then run this again."
Say = Callable[[str], None]


class Busy(DesktopStartError):
    """Another agent already has this guest's screen."""


def _err(text: str) -> None:
    print(text, file=sys.stderr, flush=True)


def home() -> Path:
    """Where each guest's settings live: a folder a guest, beside Legato's config file."""
    return cfgmod.path().parent / "vms"


def names() -> list[str]:
    """The guests `legato vm create` made on this Mac, by name."""
    root = home()
    return sorted(p.parent.name for p in root.glob("*/vm.json")) if root.is_dir() else []


def info(name: str) -> dict:
    return json.loads((home() / name / "vm.json").read_text())


def ssh_config(name: str) -> Path:
    return home() / name / "ssh_config"


class Tart:
    """The few Tart commands used here. `sh` and `spawn` are subprocess.run and subprocess.Popen (tests pass fakes)."""

    def __init__(self, sh: Callable[..., Any] = subprocess.run, spawn: Callable[..., Any] = subprocess.Popen):
        self.sh, self.spawn = sh, spawn

    def _t(self, *a: str, timeout: float | None = 120, show: bool = False) -> str:
        try:
            r = self.sh(["tart", *a], capture_output=not show, text=True, timeout=timeout)
        except FileNotFoundError:
            raise RuntimeError(TART) from None
        if r.returncode:
            raise RuntimeError(f"tart {' '.join(a)}: {((r.stderr or r.stdout or '').strip() or 'failed')[-300:]}")
        return (r.stdout or "").strip()

    def exists(self, name: str) -> bool:
        return any(line.split()[1:2] == [name] for line in self._t("list").splitlines()[1:])

    def clone(self, image: str, name: str) -> None:
        self._t("clone", image, name, timeout=None, show=True)     # the first clone downloads the image: show it

    def configure(self, name: str, memory_mb: int, cpus: int) -> None:
        self._t("set", name, "--memory", str(memory_mb), "--cpu", str(cpus))

    def ip(self, name: str, wait_s: int = 0) -> str | None:
        """The running guest's address, or None when it is not running (or has none after wait_s)."""
        try:
            return self._t("ip", name, *(["--wait", str(wait_s)] if wait_s else []), timeout=wait_s + 20) or None
        except (RuntimeError, subprocess.TimeoutExpired) as e:
            if str(e) == TART:
                raise
            return None

    def run(self, name: str, log: Path, show: bool = False) -> None:
        """Boot the guest and leave it running after this process ends. show: with its window, to watch it."""
        with open(log, "ab") as f:
            try:
                self.spawn(["tart", "run", *([] if show else ["--no-graphics"]), name], stdin=subprocess.DEVNULL,
                           stdout=f, stderr=f, start_new_session=True)
            except FileNotFoundError:
                raise RuntimeError(TART) from None

    def stop(self, name: str) -> None:
        self._t("stop", name)

    def delete(self, name: str) -> None:
        self._t("delete", name)


def _write_ssh_config(name: str, ip: str, user: str) -> None:
    d = home() / name
    q = lambda p: '"' + str(p) + '"'  # noqa: E731 - a home folder can have a space in it
    # the guest's address changes between boots, so its host key is filed under a name of its own (HostKeyAlias)
    text = (f"Host {name}\n    HostName {ip}\n    User {user}\n    IdentityFile {q(d / 'id_ed25519')}\n"
            f"    IdentitiesOnly yes\n    UserKnownHostsFile {q(d / 'known_hosts')}\n    HostKeyAlias legato-vm-{name}\n")
    path = ssh_config(name)
    if path.exists() and path.read_text() == text:
        return
    tmp = path.with_name(f"ssh_config.{os.getpid()}.tmp")       # two runs can start at once: replace, never half-write
    tmp.write_text(text)
    os.replace(tmp, path)


def _ssh(name: str, remote: str, sh: Callable[..., Any], stdin: str = "", timeout: float = 120,
         show: bool = False) -> tuple[int, str]:
    """Run `remote` in the guest with its key. (exit code, output)."""
    r = sh(ssh_command(name, remote, config=ssh_config(name)), input=stdin, capture_output=not show, text=True,
           timeout=timeout)
    return r.returncode, ((r.stdout or "") + (r.stderr or "")) if not show else ""


def _authorize(name: str, password: str, sh: Callable[..., Any], tries: int = 30, pause_s: float = 2.0) -> None:
    """Put this guest's public key in its authorized_keys, signing in once with the image's password. The password
    goes to ssh through an askpass program that reads it from the environment: never a command line or a file. The
    guest's host key is recorded on this first connection, made on the host-only network to a VM just created here;
    every later connection requires that key."""
    d = home() / name
    if not (d / "id_ed25519").exists():
        r = sh(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", f"legato-vm-{name}", "-f", str(d / "id_ed25519")],
               capture_output=True, text=True, timeout=30)
        if r.returncode:
            raise RuntimeError(f"ssh-keygen: {(r.stderr or '').strip()[-200:]}")
    pub = (d / "id_ed25519.pub").read_text()
    out = ""
    for _ in range(tries):
        code, out = _password_ssh(name, password, sh, "umask 077; mkdir -p ~/.ssh && cat >> ~/.ssh/authorized_keys",
                                  stdin=pub, accept_new=True)
        if code == 0:
            return
        if "Permission denied" in out:
            raise RuntimeError(f"the guest refused the password for {info_user(name)}. Images other than Cirrus Labs' "
                               "need LEGATO_VM_PASSWORD (and --user) set to the guest account's.")
        time.sleep(pause_s)                         # the guest has an address before its SSH server answers
    raise RuntimeError(f"no SSH to the guest: {out.strip()[-200:]}")


def info_user(name: str) -> str:
    m = re.search(r"^\s*User (\S+)", ssh_config(name).read_text(), re.M)
    return m.group(1) if m else USER


def _password_ssh(name: str, password: str, sh: Callable[..., Any], remote: str, stdin: str = "",
                  accept_new: bool = False) -> tuple[int, str]:
    with tempfile.TemporaryDirectory() as tmp:
        askpass = Path(tmp) / "askpass"
        askpass.write_text('#!/bin/sh\nprintf "%s\\n" "$LEGATO_VM_PASSWORD"\n')
        askpass.chmod(0o700)
        env = {**os.environ, "SSH_ASKPASS": str(askpass), "SSH_ASKPASS_REQUIRE": "force",
               "LEGATO_VM_PASSWORD": password, "DISPLAY": os.environ.get("DISPLAY", ":0")}
        r = sh(["ssh", "-F", str(ssh_config(name)), "-T", "-a", "-x", "-o", "BatchMode=no",
                "-o", "PubkeyAuthentication=no", "-o", "PreferredAuthentications=password,keyboard-interactive",
                "-o", "NumberOfPasswordPrompts=1", "-o", "ConnectTimeout=10",
                "-o", f"StrictHostKeyChecking={'accept-new' if accept_new else 'yes'}", "--", name, remote],
               input=stdin, capture_output=True, text=True, timeout=60, env=env)
    return r.returncode, (r.stdout or "") + (r.stderr or "")


def _install_script(package: str) -> str:
    """What runs in the guest: Legato in a virtualenv, no sleep, and no more SSH sign-ins by password."""
    return f"""set -e
PY=$(ls /opt/homebrew/bin/python3.1[0-9] /usr/local/bin/python3.1[0-9] 2>/dev/null | sort -t. -k2 -n | tail -1)
[ -n "$PY" ] || {{ echo "no Python 3.10 or newer in the guest (looked in Homebrew's folders)"; exit 3; }}
"$PY" -m venv "$HOME/.legato-vm"
{GUEST_PYTHON} -m pip -q install --upgrade pip
{GUEST_PYTHON} -m pip -q install {shlex.quote(package)}
sudo -n pmset -a sleep 0 displaysleep 0 disksleep 0 >/dev/null 2>&1 || true
defaults -currentHost write com.apple.screensaver idleTime -int 0 || true
printf 'PasswordAuthentication no\\nKbdInteractiveAuthentication no\\n' \\
    | sudo -n tee /etc/ssh/sshd_config.d/000-legato.conf >/dev/null 2>&1 || true
{GUEST_PYTHON} -I -m legato.mac_vm --check
"""


def default_package() -> str:
    from legato import __version__
    return f"legatolabs=={__version__}"


def _install(name: str, package: str, sh: Callable[..., Any], say: Say) -> None:
    say(f"Installing {package} in the guest...")
    code, out = _ssh(name, "bash -l -s", sh, stdin=_install_script(package), timeout=1200)
    if code:
        raise RuntimeError(f"setting up the guest failed: {out.strip()[-600:]}")
    meta = info(name)
    meta["package"] = package
    (home() / name / "vm.json").write_text(json.dumps(meta, indent=1))


def _next_name() -> str:
    taken = set(names())
    return next(f"legato-{i}" for i in range(1, 100) if f"legato-{i}" not in taken)


def create(name: str | None = None, *, image: str = IMAGE, memory_mb: int = 5120, cpus: int = 4, user: str = USER,
           package: str | None = None, password: str | None = None, tart: Tart | None = None,
           sh: Callable[..., Any] = subprocess.run, say: Say = print) -> str:
    """Make a macOS guest that agents can work in, and leave it running: clone `image`, boot it without a window,
    give it a key of its own, install Legato in it and check that its screen can be seen and driven. Returns its
    name. RuntimeError, in one line, for whatever stopped it; a guest that failed half way is removed."""
    if sys.platform != "darwin" or platform.machine() != "arm64":
        raise RuntimeError("macOS guests need an Apple silicon Mac (elsewhere: --sandbox docker)")
    tart = tart or Tart(sh)
    name = name or _next_name()
    if not NAME.fullmatch(name):
        raise RuntimeError(f"{name!r}: a name is lower-case letters, digits and hyphens, such as legato-1")
    d = home() / name
    if (d / "vm.json").exists() or tart.exists(name):
        raise RuntimeError(f"there is already a VM named {name}: `legato vm start {name}`, or pick another name")
    say(f"Creating {name} from {image}. The first time, Tart downloads the image, which is tens of GB.")
    tart.clone(image, name)
    try:
        tart.configure(name, memory_mb, cpus)
        d.mkdir(parents=True, exist_ok=True)
        d.chmod(0o700)
        (d / "vm.json").write_text(json.dumps({"name": name, "image": image, "user": user, "created": time.time()},
                                              indent=1))
        say("Starting it (no window: `legato vm start NAME --show` opens one)...")
        _boot(name, tart, user=user)
        _authorize(name, password if password is not None else os.environ.get("LEGATO_VM_PASSWORD", "admin"), sh)
        _install(name, package or default_package(), sh, say)
        if _password_ssh(name, os.environ.get("LEGATO_VM_PASSWORD", "admin") if password is None else password, sh,
                         "true")[0] == 0:
            say("Note: the guest still accepts SSH sign-ins by password (it could not be turned off there).")
    except BaseException:
        for undo in (lambda: tart.stop(name), lambda: tart.delete(name), lambda: shutil.rmtree(d, ignore_errors=True)):
            try:
                undo()
            except Exception:  # noqa: BLE001 - report what failed first
                pass
        raise
    say(f'Ready. Try: legato run "Open TextEdit and write a haiku" --desktop vm:{name}')
    return name


def _boot(name: str, tart: Tart, user: str | None = None, show: bool = False) -> str:
    """Start the guest if it is stopped, and point its SSH settings at the address it has now."""
    ip = tart.ip(name)
    if ip is None:
        tart.run(name, home() / name / "tart.log", show=show)
        ip = tart.ip(name, wait_s=180)
        if ip is None:
            tail = ""
            try:
                tail = (home() / name / "tart.log").read_text(errors="replace").strip()[-300:]
            except OSError:
                pass
            raise RuntimeError(f"{name} did not start" + (f": {tail}" if tail else "")
                               + ". macOS runs at most two macOS guests at once.")
    _write_ssh_config(name, ip, user or info(name).get("user", USER))
    return ip


def start(name: str, show: bool = False, tart: Tart | None = None, sh: Callable[..., Any] = subprocess.run,
          tries: int = 60) -> None:
    """Start a guest and wait until it answers. show: with its window."""
    _known(name)
    _boot(name, tart or Tart(sh), show=show)
    out = ""
    for _ in range(tries):
        code, out = _ssh(name, "true", sh, timeout=20)
        if code == 0:
            return
        time.sleep(2)
    raise RuntimeError(f"{name} started but does not answer over SSH: {out.strip()[-200:]}")


def stop(name: str, tart: Tart | None = None, sh: Callable[..., Any] = subprocess.run, wait_s: float = 90) -> None:
    """Shut the guest down from inside and wait for it, so its last writes reach the disk; then stop the VM."""
    _known(name)
    tart = tart or Tart(sh)
    if tart.ip(name) is None:
        return
    try:
        _ssh(name, "sync; sleep 1; sudo -n shutdown -h now", sh, timeout=30)
    except subprocess.TimeoutExpired:
        pass
    t = time.monotonic()
    while tart.ip(name) is not None and time.monotonic() - t < wait_s:
        time.sleep(2)
    try:
        tart.stop(name)
    except RuntimeError:
        pass                                        # already off


def delete(name: str, tart: Tart | None = None, sh: Callable[..., Any] = subprocess.run) -> None:
    """Remove the guest, its disk and its settings."""
    _known(name)
    tart = tart or Tart(sh)
    for step in (tart.stop, tart.delete):
        try:
            step(name)
        except RuntimeError:
            pass
    shutil.rmtree(home() / name, ignore_errors=True)


def _known(name: str) -> None:
    if name not in names():
        made = ", ".join(names())
        raise RuntimeError(f"no VM named {name}" + (f" (there is: {made})" if made else "")
                           + f": `legato vm create {name}` makes it")


def ready(name: str, tart: Tart | None = None, say: Say = _err) -> Path | None:
    """The SSH config file for a guest `legato vm create` made, starting the guest if it is stopped. None for any
    other name: an SSH alias of a guest you set up yourself, in your own SSH config."""
    if name not in names():
        return None
    tart = tart or Tart()
    if tart.ip(name) is None:
        say(f"Starting the VM {name}...")
        start(name, tart=tart)
    else:
        _boot(name, tart)
    return ssh_config(name)


# A whole Mac desktop of its own: what the Mac's screen can do, without the person's pointer and keyboard.
GUEST = Capabilities(os="macos", shell="bash", applescript=True)


class GuestEnv(Env):
    """A macOS guest's whole screen, as a desktop for `Harness.run`. `argv` starts `legato.mac_vm --env` in the guest
    (an ssh command); requests and screenshots travel on its stdin and stdout. The guest waits for its own screen
    after each action, as legato.local() does. `confirm(description) -> bool` is asked here, on the host, before a
    risky action in the guest; None runs them all. `shell` runs a command in the guest."""

    def __init__(self, argv: list[str], *, name: str = "", confirm: safety.Confirm | None = None,
                 start_timeout_s: float = 45.0, popen: Callable[..., Any] = subprocess.Popen):
        super().__init__(screenshot=lambda: self.observe().screenshot)
        self.name, self.confirm = name, confirm
        self._lock = threading.Lock()
        self._lines: queue.Queue = queue.Queue()
        self._errlog = tempfile.TemporaryFile()
        self._p = popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self._errlog, text=True, bufsize=1)
        threading.Thread(target=self._pump, daemon=True).start()
        try:
            hello = self._read(start_timeout_s)
        except DesktopError as e:
            self.close()
            why = str(e)
            if "already controls this VM" in why:
                raise Busy(f"the VM {name} is in use: another agent has its screen") from None
            hint = (f"`legato vm check {name}` says what it needs" if name in names() else
                    f"no VM here has that name (`legato vm list`), so {name} was read as an SSH alias of your own")
            raise DesktopStartError(f"cannot use the VM {name}: {why}. {hint}") from None
        if hello.get("protocol") != PROTOCOL:
            self.close()
            raise DesktopStartError(f"the VM {name} has another version of Legato ({hello.get('version')}): "
                                    f"`legato vm update {name}` installs this one")

    def _pump(self) -> None:
        try:
            for line in self._p.stdout:
                self._lines.put(line)
        except (OSError, ValueError):
            pass
        self._lines.put(None)

    def _stderr_tail(self) -> str:
        try:
            self._errlog.seek(0)
            lines = [x for x in self._errlog.read().decode(errors="replace").splitlines() if x.strip()]
            return lines[-1][-300:] if lines else ""
        except (OSError, ValueError):
            return ""

    def _read(self, timeout_s: float) -> dict:
        try:
            line = self._lines.get(timeout=timeout_s)
        except queue.Empty:
            raise DesktopError(f"no answer in {timeout_s:g} s") from None
        if line is None:
            self._lines.put(None)                   # every later read ends the same way
            raise DesktopError(self._stderr_tail() or "the connection closed")
        try:
            return json.loads(line)
        except ValueError:
            raise DesktopError(f"not a reply: {line.strip()[:120]!r}") from None

    def _call(self, request: dict, timeout_s: float = 60.0) -> dict:
        needs_yes: safety.NeedsYes | None = None
        with self._lock:
            try:
                self._p.stdin.write(json.dumps(request) + "\n")
                self._p.stdin.flush()
                while True:
                    reply = self._read(timeout_s)
                    if "ask" not in reply:
                        break
                    try:                            # the guest asks before a risky action: the host's confirm decides
                        yes = bool(self.confirm(str(reply["ask"]))) if self.confirm is not None else True
                    except safety.NeedsYes as e:    # nobody to ask: the action is not run, and the run ends
                        yes, needs_yes = False, e
                    self._p.stdin.write(json.dumps({"answer": yes}) + "\n")
                    self._p.stdin.flush()
            except (BrokenPipeError, OSError, ValueError):
                raise DesktopError(f"the VM {self.name} disconnected: {self._stderr_tail() or 'no reason given'}") from None
        if needs_yes is not None:
            raise needs_yes
        if "error" in reply:
            kind, why = reply.get("kind"), str(reply["error"])
            if kind == "unavailable":
                raise safety.Unavailable(why)
            if kind == "denied":
                raise safety.Denied(why)
            if kind == "stopped":
                raise safety.Stopped(why)
            raise DesktopError(why)
        return reply

    def _obs(self, reply: dict) -> Obs:
        self.last = dict(reply.get("last") or {})
        return Obs(base64.b64decode(reply["png"]), int(reply["width"]), int(reply["height"]))

    def observe(self) -> Obs:
        return self._obs(self._call({"op": "observe"}))

    def act(self, action: Action, *, settle: bool = True) -> Obs:
        if action.done:
            return self.observe()
        return self._obs(self._call({"op": "act", "action": action.to_dict(), "settle": settle}))

    def shell(self, cmd: str, timeout_s: float = 30.0) -> str:    # type: ignore[override]
        return str(self._call({"op": "shell", "cmd": cmd, "timeout_s": timeout_s}, timeout_s=timeout_s + 20)["out"])

    def describe(self) -> str:
        return f"the macOS VM {self.name}"

    def capabilities(self) -> Capabilities:
        return GUEST

    def close(self) -> None:
        """End this connection. The guest, and the apps open in it, keep running."""
        p = self._p
        try:
            if p.poll() is None:
                p.stdin.write(json.dumps({"op": "close"}) + "\n")
                p.stdin.flush()
                p.stdin.close()
                p.wait(timeout=5)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass
        if p.poll() is None:
            p.kill()
        try:
            self._errlog.close()
        except OSError:
            pass


def desktop(name: str | None = None, *, confirm: safety.Confirm | None = None, tart: Tart | None = None,
            popen: Callable[..., Any] = subprocess.Popen, say: Say = _err) -> GuestEnv:
    """Open a guest's screen for one agent. `name`: a guest `legato vm create` made (started if it is stopped) or the
    SSH alias of one you set up yourself; None takes the first guest no other agent is using. DesktopStartError when
    there is none, when it is in use, or when it cannot be reached."""
    if name is None:
        mine = names()
        if not mine:
            raise DesktopStartError("there is no VM yet: `legato vm create` makes one")
        for n in mine:
            try:
                return desktop(n, confirm=confirm, tart=tart, popen=popen, say=say)
            except Busy:
                continue
        raise DesktopStartError(f"every VM is in use ({', '.join(mine)}): wait for one, or `legato vm create` another "
                                "(macOS runs at most two macOS guests at once)")
    remote = f"exec {GUEST_PYTHON} -I -m legato.mac_vm --env --wait cells" + (" --ask" if confirm is not None else "")
    try:
        argv = ssh_command(name, remote)
        config = ready(name, tart=tart, say=say)
    except (ValueError, RuntimeError, subprocess.SubprocessError, OSError) as e:
        raise DesktopStartError(f"cannot start the VM {name}: {e}") from None
    try:
        return GuestEnv(ssh_command(name, remote, config=config) if config else argv, name=name, confirm=confirm,
                        popen=popen)
    except OSError as e:                              # no ssh on this computer
        raise DesktopStartError(f"cannot start the VM {name}: {e}") from None


def spec_name(desktop_spec: str) -> str | None:
    """"vm" -> None (any free guest), "vm:NAME" -> NAME. ValueError for anything else."""
    if desktop_spec == "vm":
        return None
    if desktop_spec.startswith("vm:") and len(desktop_spec) > 3:
        return desktop_spec[3:]
    raise ValueError(f"{desktop_spec!r} is not a VM: use vm or vm:NAME")


def is_spec(desktop_spec: str | None) -> bool:
    return bool(desktop_spec) and (desktop_spec == "vm" or desktop_spec.startswith("vm:"))


USAGE = """usage: legato vm COMMAND

  legato vm create [NAME]     make a macOS guest with Legato in it and leave it running (default name: legato-1)
          [--image IMAGE] [--memory MB] [--cpus N] [--user NAME] [--package SPEC]
  legato vm list              the guests, and which are running
  legato vm start NAME        boot it (--show: with its window, to watch or sign in to apps)
  legato vm stop NAME         shut it down
  legato vm check NAME        can its screen be seen and driven
  legato vm update NAME       install this version of Legato in it (--package SPEC for another)
  legato vm ssh NAME [CMD]    a shell in it, or one command
  legato vm delete NAME       remove it and its disk (--yes: without asking)

Then: legato run "..." --desktop vm[:NAME]   or   legato mcp --desktop vm:NAME   (docs/guides/mac-vm.md)"""


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(USAGE)
        return 0
    ap = argparse.ArgumentParser(prog="legato vm", usage=USAGE)
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("create")
    c.add_argument("name", nargs="?")
    c.add_argument("--image", default=IMAGE)
    c.add_argument("--memory", type=int, default=5120, metavar="MB")
    c.add_argument("--cpus", type=int, default=4)
    c.add_argument("--user", default=USER)
    c.add_argument("--package", help="what pip installs in the guest (default: this version of legatolabs)")
    sub.add_parser("list")
    for cmd in ("start", "stop", "check", "update", "delete", "ssh"):
        p = sub.add_parser(cmd)
        p.add_argument("name")
        if cmd == "start":
            p.add_argument("--show", action="store_true")
        if cmd == "update":
            p.add_argument("--package")
        if cmd == "delete":
            p.add_argument("--yes", action="store_true")
        if cmd == "ssh":
            p.add_argument("command", nargs=argparse.REMAINDER)
    a = ap.parse_args(argv)
    try:
        if a.cmd == "create":
            create(a.name, image=a.image, memory_mb=a.memory, cpus=a.cpus, user=a.user, package=a.package)
        elif a.cmd == "list":
            tart = Tart()
            for n in names():
                ip = tart.ip(n)
                print(f"{n}  {'running at ' + ip if ip else 'stopped'}")
            if not names():
                print("No VMs yet: legato vm create")
        elif a.cmd == "start":
            start(a.name, show=a.show)
            print(f"{a.name} is running")
        elif a.cmd == "stop":
            stop(a.name)
            print(f"{a.name} is stopped")
        elif a.cmd in ("check", "update", "ssh"):
            _known(a.name)
            config = ready(a.name)
            if a.cmd == "update":
                _install(a.name, a.package or default_package(), subprocess.run, print)
                print(f"{a.name} is up to date")
            elif a.cmd == "check":
                return subprocess.run(ssh_command(a.name, f"exec {GUEST_PYTHON} -I -m legato.mac_vm --check",
                                                  config=config)).returncode
            else:
                args = ["ssh", "-F", str(config), *([] if a.command else ["-t"]), a.name, *a.command]
                return subprocess.run(args).returncode
        elif a.cmd == "delete":
            _known(a.name)
            if not a.yes:
                if not safety.at_terminal():
                    raise RuntimeError(f"deleting {a.name} removes its disk: pass --yes to do it without asking")
                if input(f"Delete {a.name}, its disk and everything in it? [y/N] ").strip().lower() not in ("y", "yes"):
                    print("Kept.")
                    return 1
            delete(a.name)
            print(f"{a.name} is deleted")
    except (RuntimeError, OSError, subprocess.SubprocessError) as e:
        print(f"legato vm: {e}", file=sys.stderr)
        return 1
    return 0

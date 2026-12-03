"""The guest side of a persistent Apple silicon macOS VM, reached over SSH: an MCP server on its foreground screen
(`legato mcp --mac-vm`), or the screen itself as JSON lines for an agent that runs on the host (`legato run --vm`,
legato.vm.GuestEnv). `legato vm create` makes such a guest (legato/vm.py)."""
from __future__ import annotations

import argparse
import base64
import json
import os
import platform
import re
import shlex
import stat
import subprocess
import sys
import threading
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, NoReturn

from legato import safety
from legato.actions import Action
from legato.env import Obs
from legato.local import LocalEnv


PROTOCOL = 1          # of the JSON lines `--env` speaks; the host refuses a guest that speaks another
GUEST_PYTHON = '"$HOME/.legato-vm/bin/python"'


def ssh_command(alias: str, remote_command: str, config: str | os.PathLike | None = None) -> list[str]:
    """Use an SSH config host alias with a previously verified host key. Keep stdout for the protocol. `config`: the
    SSH config file to read instead of the person's own (a guest `legato vm create` made has one of its own)."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", alias):
        raise ValueError("--mac-vm needs an SSH host alias, such as legato-guest (set User in ~/.ssh/config)")
    return ["ssh", *(["-F", str(config)] if config else []),
            "-T", "-a", "-x", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
            "-o", "ClearAllForwardings=yes", "-o", "ControlPath=none", "-o", "PermitLocalCommand=no",
            "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=2",
            "--", alias, remote_command]


def connect(options: argparse.Namespace) -> NoReturn:
    """Replace the host process with SSH, preserving the MCP client's stdio and shutdown semantics."""
    guest_args = ["--serve", "--image-format", options.image_format, "--wait-scope", options.wait_scope]
    if options.record is not None:
        guest_args.append(f"--record={options.record}")
    if options.fixed_wait is not None:
        guest_args.extend(["--fixed-wait", str(options.fixed_wait)])
    if options.max_requests_per_task is not None:
        guest_args.extend(["--max-requests-per-task", str(options.max_requests_per_task)])
    if options.yes:
        guest_args.append("--yes")
    command = f"exec {GUEST_PYTHON} -I -m legato.mac_vm " + shlex.join(guest_args)
    from legato import vm
    ssh_command(options.mac_vm, command)                    # a name that is no alias fails before a VM is started
    try:
        config = vm.ready(options.mac_vm)                   # a guest of `legato vm create`: started if it is stopped
    except RuntimeError as e:
        raise ValueError(str(e)) from None
    args = ssh_command(options.mac_vm, command, config=config)
    os.execvp(args[0], args)


def verify_console() -> None:
    """Require the guest's unlocked, logged-in GUI session to belong to this SSH account."""
    import Quartz

    uid = os.getuid()
    session = Quartz.CGSessionCopyCurrentDictionary()
    if (uid == 0 or os.stat("/dev/console").st_uid != uid or not session
            or session.get(Quartz.kCGSessionUserIDKey) != uid
            or not session.get(Quartz.kCGSessionOnConsoleKey)
            or not session.get(Quartz.kCGSessionLoginDoneKey)
            or session.get("CGSSessionScreenIsLocked")):
        raise RuntimeError("the guest needs an unlocked graphical login for the SSH user")


def verify_guest() -> None:
    """Check the machine and the permissions from the process that will capture and post input."""
    if sys.platform != "darwin" or platform.machine() != "arm64":
        raise RuntimeError("the guest must be an Apple silicon macOS VM running native arm64 Python")
    result = subprocess.run(["/usr/sbin/sysctl", "-n", "hw.model"], check=True, capture_output=True,
                            text=True, timeout=5)
    if not re.fullmatch(r"VirtualMac[0-9]+,[0-9]+", result.stdout.strip()):
        raise RuntimeError("refusing to drive this machine: hw.model must identify a VirtualMac guest")
    verify_console()
    permissions = safety.permissions()
    for key, name in (("screen_recording", "Screen Recording"), ("accessibility", "Accessibility")):
        if permissions.get(key, {}).get("ok") is not True:
            raise RuntimeError(f"cannot verify {name} in the guest for the SSH-launched driver; check the guest's "
                               "Privacy & Security settings and reconnect")


@contextmanager
def foreground_claim(path: Path) -> Iterator[None]:
    """Keep one connection in control of the guest user's screen, including between desktop handles."""
    import fcntl

    fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_CREAT, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise RuntimeError("invalid guest foreground lock file")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("another Legato MCP client already controls this VM; disconnect it first") from None
        yield
    finally:
        # Keep the inode in place for the next connection. Closing the fd releases its kernel lock.
        os.close(fd)


class GuestScreen(LocalEnv):
    def act(self, action: Action, *, settle: bool = True) -> Obs:
        verify_console()
        return super().act(action, settle=settle)

    def observe(self) -> Obs:
        verify_console()
        return super().observe()


def serve(options: argparse.Namespace, lock_path: Path) -> None:
    from legato.mcp_server import build_server

    slot = threading.Lock()

    def factory(_resolution: tuple[int, int]) -> tuple[Callable[[], None], LocalEnv]:
        if not slot.acquire(blocking=False):
            raise RuntimeError("this VM has one foreground desktop; use its existing desktop_id, or close it first")
        with ExitStack() as opening:
            opening.callback(slot.release)
            verify_console()
            env = GuestScreen(fixed_wait_s=options.fixed_wait, wait_scope=options.wait_scope,
                              confirm=None if options.yes else safety.deny)
            opening.callback(env.close)
            return opening.pop_all().close, env

    with foreground_claim(lock_path):
        server = build_server(factory, record=options.record, image_format=options.image_format,
                              max_requests_per_task=options.max_requests_per_task,
                              about="This is the whole screen of a persistent macOS VM. All input, apps, shell "
                                    "commands and screenshots use the guest. One desktop may be open at a time. "
                                    "Closing it releases the screen handle and leaves the guest's apps running.")
        try:
            server.run()
        finally:
            server.close_left()


def _reply(obs: Obs, last: dict) -> dict:
    return {"png": base64.b64encode(obs.screenshot).decode("ascii"), "width": obs.width, "height": obs.height,
            "last": last}


def serve_env(options: argparse.Namespace, lock_path: Path, inp: Any = None, out: Any = None) -> None:
    """The guest's screen for one agent on the host, as JSON lines: a request a line on stdin, a reply a line on
    stdout. Requests: {"op": "observe"}, {"op": "act", "action": {...}, "settle": bool}, {"op": "shell", "cmd": str,
    "timeout_s": float}, {"op": "close"}. A reply is the screenshot ({"png": base64, "width", "height", "last":
    timings}), {"out": text}, or {"error": text, "kind": "denied" | "unavailable" | "stopped" | "desktop"}. With
    --ask, a risky action first sends {"ask": description} and waits for {"answer": bool}: the person at the host's
    terminal decides, not the guest."""
    from legato import __version__
    from legato.tools import local_shell

    if out is None:
        out = os.fdopen(os.dup(1), "w", buffering=1)
        os.dup2(2, 1)                             # anything else this process prints goes to stderr
    inp = inp or sys.stdin

    def send(obj: dict) -> None:
        out.write(json.dumps(obj, default=str) + "\n")
        out.flush()

    def ask(description: str) -> bool:
        send({"ask": description})
        line = inp.readline()
        if not line:
            raise safety.Stopped("the host disconnected")
        return bool(json.loads(line).get("answer"))

    with foreground_claim(lock_path):
        verify_console()
        env = GuestScreen(fixed_wait_s=options.fixed_wait, wait_scope=options.wait_scope, wait=options.wait,
                          confirm=ask if options.ask else None)
        try:
            send({"ok": True, "protocol": PROTOCOL, "version": __version__})
            for line in inp:
                if not line.strip():
                    continue
                try:
                    req = json.loads(line)
                    op = req.get("op")
                    if op == "close":
                        break
                    if op == "observe":
                        send(_reply(env.observe(), env.last))
                    elif op == "act":
                        obs = env.act(Action.from_dict(req["action"]), settle=bool(req.get("settle", True)))
                        send(_reply(obs, env.last))
                    elif op == "shell":
                        send({"out": local_shell(str(req["cmd"]), float(req.get("timeout_s", 30.0)))})
                    else:
                        send({"error": f"unknown request {op!r}", "kind": "desktop"})
                except safety.Unavailable as e:
                    send({"error": str(e), "kind": "unavailable"})
                except safety.Denied as e:
                    send({"error": str(e), "kind": "denied"})
                except safety.Stopped as e:
                    send({"error": str(e), "kind": "stopped"})
                except Exception as e:  # noqa: BLE001 - the host raises it as a DesktopError and decides
                    send({"error": f"{type(e).__name__}: {e}"[:500], "kind": "desktop"})
        finally:
            env.close()


def main(argv: list[str] | None = None) -> int:
    from legato.mcp_server import add_screen_options

    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="check guest identity, login and GUI permissions")
    mode.add_argument("--serve", action="store_true", help="run the guest MCP server on stdio")
    mode.add_argument("--env", action="store_true", help="serve this screen to an agent on the host, as JSON lines")
    add_screen_options(parser)
    parser.add_argument("--wait", choices=("screen", "cells"), default="screen",
                        help="with --env: how the wait for the screen is decided (legato.local's wait)")
    parser.add_argument("--ask", action="store_true", help="with --env: ask the host before a risky action")
    options = parser.parse_args(argv)
    try:
        verify_guest()
        if options.check:
            print("Ready: macOS VM, active console user, Screen Recording and Accessibility verified")
            return 0
        import pwd
        directory = Path(pwd.getpwuid(os.getuid()).pw_dir) / ".legato-vm"
        (serve_env if options.env else serve)(options, directory / "foreground.lock")
        return 0
    except (ImportError, OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        print(f"legato mac-vm: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

"""Forward MCP over SSH to the foreground screen of a persistent Apple silicon macOS VM."""
from __future__ import annotations

import argparse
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
from typing import Callable, Iterator, NoReturn

from legato import safety
from legato.actions import Action
from legato.env import Obs
from legato.local import LocalEnv


def ssh_command(alias: str, remote_command: str) -> list[str]:
    """Use an SSH config host alias with a previously verified host key. Keep stdout for the protocol."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", alias):
        raise ValueError("--mac-vm needs an SSH host alias, such as legato-guest (set User in ~/.ssh/config)")
    return ["ssh", "-T", "-a", "-x", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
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
    command = 'exec "$HOME/.legato-vm/bin/python" -I -m legato.mac_vm ' + shlex.join(guest_args)
    args = ssh_command(options.mac_vm, command)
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


def main(argv: list[str] | None = None) -> int:
    from legato.mcp_server import add_screen_options

    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="check guest identity, login and GUI permissions")
    mode.add_argument("--serve", action="store_true", help="run the guest MCP server on stdio")
    add_screen_options(parser)
    options = parser.parse_args(argv)
    try:
        verify_guest()
        if options.check:
            print("Ready: macOS VM, active console user, Screen Recording and Accessibility verified")
            return 0
        import pwd
        directory = Path(pwd.getpwuid(os.getuid()).pw_dir) / ".legato-vm"
        serve(options, directory / "foreground.lock")
        return 0
    except (ImportError, OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        print(f"legato mac-vm: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

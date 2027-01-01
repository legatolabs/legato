"""`legato mcp`: the server's options, this computer's or a sandbox's desktop, and --mac-vm over SSH."""
from __future__ import annotations

import argparse
import importlib.util
import os
import re
import shlex
import sys
import threading
from typing import Callable, NoReturn

from legato import config, providers, safety
from legato.desktops import background as bgmod
from legato.desktops.env import Env
from legato.desktops.local import LocalEnv
from legato.mcp_server.server import build_server


def add_screen_options(ap: argparse.ArgumentParser) -> None:
    ap.add_argument("--record", metavar="DIR", help="save every screenshot the agent gets, with a log of its actions, "
                                                   "under DIR/<desktop_id>/")
    ap.add_argument("--max-requests-per-task", type=int, metavar="N",
                    help="send at most N model HTTP requests per desktop_run_task invocation, including retries")
    ap.add_argument("--max-tasks", type=int, metavar="N", default=5,
                    help="run at most N desktop_run_task(wait=False) tasks at once (default 5)")
    ap.add_argument("--image-format", choices=("jpeg", "png"), default="jpeg",
                    help="screenshots the agent gets: jpeg (default, about a fifth of the bytes) or png (lossless)")
    ap.add_argument("--fixed-wait", type=float, metavar="S",
                    help="sleep S seconds after every action instead of waiting for the screen (a baseline to "
                         "compare against, as in docs/benchmarks.md)")
    ap.add_argument("--wait-scope", choices=("screen", "app"), default="screen",
                    help="with --local on macOS: what the wait for the screen watches, all of it (default) or only "
                         "the front app's windows, so another app animating doesn't hold every action to the cap")
    ap.add_argument("--yes", action="store_true",
                    help="on this computer: run risky actions (Cmd+Q, a typed rm or sudo: legato.safety's list) "
                         "without asking. By default they are refused, since nobody is at the server's terminal to "
                         "say yes, and a client's approval of a tool call is not approval of each action in it")


# ------------------------------------------------------------ --mac-vm: this server's tools on a macOS VM's screen, over SSH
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
    if options.max_tasks != 5:
        guest_args.extend(["--max-tasks", str(options.max_tasks)])
    if options.yes:
        guest_args.append("--yes")
    command = 'exec "$HOME/.legato-vm/bin/python" -I -m legato.mac_vm ' + shlex.join(guest_args)
    args = ssh_command(options.mac_vm, command)
    os.execvp(args[0], args)


CLOUD_ABOUT = ("Where a task runs: a public website that needs no sign-in can run with cloud=True (a fresh cloud "
               "desktop, nothing on this Mac). A site the user is signed in to, a Mac app or localhost must run on this "
               "Mac.")


def _has_e2b() -> bool:
    return importlib.util.find_spec("e2b_desktop") is not None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="legato mcp", description="MCP server: a desktop for any agent")
    where = ap.add_mutually_exclusive_group()
    where.add_argument("--sandbox", "--desktop", default=None,
                    help="docker (a desktop container), e2b (a cloud desktop), local (this screen), or your own: "
                         "path/to/file.py:function or module:function returning a legato Env (docs/sandboxes.md). "
                         "Default: the desktop legato setup saved; with none saved, the background on a Mac and this "
                         "screen elsewhere")
    where.add_argument("--local", "--screen", action="store_true", help="the same as --sandbox local (moves your real mouse)")
    where.add_argument("--mac-vm", metavar="SSH_ALIAS", help="control a persistent Apple silicon macOS VM over SSH "
                       "(experimental); --record writes inside the guest")
    add_screen_options(ap)
    where.add_argument("--background", action="store_true",
                    help="macOS: work in one app's window (desktop_open's app) without moving your mouse or taking "
                         "the screen, so you can keep using the Mac (docs/sandboxes.md)")
    ap.add_argument("--cloud", metavar="SPEC", default="e2b",
                    help="the sandbox desktop_run_task(cloud=True) starts for each task: e2b (default), docker, "
                         "docker:IMAGE, or your own (Daytona, Modal, a VM) as path/to/file.py:function or "
                         "module:function (docs/sandboxes.md)")
    ap.add_argument("--allow-app", metavar="APP", action="append",
                    help="macOS background mode: allow an installed app by name or bundle identifier and disable "
                         "desktop_shell. Repeat for more apps; the first is the default for new desktops.")
    a = ap.parse_args(argv)
    if a.max_tasks < 1:
        ap.error("--max-tasks must be a positive integer")
    if a.max_requests_per_task is not None and a.max_requests_per_task < 0:
        ap.error("--max-requests-per-task must be a nonnegative integer")
    if a.mac_vm is not None:
        if a.allow_app:
            ap.error("--allow-app requires a macOS background desktop")
        if a.cloud != "e2b":
            ap.error("--cloud does not reach a --mac-vm guest; its cloud=True tasks use E2B")
        try:
            connect(a)
        except (ValueError, OSError) as e:
            ap.error(str(e))
        return 0
    desktop = "background" if a.background else "screen" if a.local else a.sandbox
    try:
        selected = config.desktop_spec(desktop or config.load().desktop or config.default_desktop())
    except ValueError as e:
        ap.error(str(e))
    a.background = selected == "background"
    if a.allow_app and not a.background:
        ap.error("--allow-app requires a macOS background desktop")
    if a.background and sys.platform != "darwin":
        ap.error("background mode requires macOS; use --local for the foreground screen or --sandbox docker")
    spec = "local" if selected in ("background", "screen") else selected
    try:
        make = providers.load(spec)
    except (ImportError, AttributeError, OSError, SyntaxError, ValueError) as e:
        ap.error(f"cannot load desktop {selected!r}: {e}")
    try:
        cloud_spec = config.desktop_spec(a.cloud)
    except ValueError as e:
        ap.error(f"--cloud {e}")
    if cloud_spec in ("local", "background", "screen"):
        ap.error("--cloud takes a sandbox each task can have to itself: e2b, docker, docker:IMAGE, or your own")
    make_cloud = None
    if cloud_spec not in (spec, "e2b"):
        try:
            make_cloud = providers.load(cloud_spec)
        except (ImportError, AttributeError, OSError, SyntaxError, ValueError) as e:
            ap.error(f"cannot load --cloud {cloud_spec!r}: {e}")
    if spec == "local" and a.wait_scope != "screen":
        def make(w, h):  # noqa: F811 - the same desktop, with the wait on the front app's windows
            return providers.local(w, h, wait_scope=a.wait_scope)
    providers.warm(spec)                       # e.g. pull the desktop image while the agent gets going
    # this computer's risky actions: an MCP server's stdin is the client's pipe, so "auto" would ask nobody and run
    # them all; they are refused instead (desktop_act's, and the shell and AppleScript steps of desktop_run_task)
    confirm = None if a.yes else safety.default_confirm(unattended=safety.deny)

    def factory(res):
        sb, env = make(*res)
        if a.fixed_wait is not None:
            env.fixed_wait_s = a.fixed_wait
        if isinstance(env, LocalEnv):
            env.confirm = confirm
        return sb, env

    def cloud(res):                            # desktop_run_task(cloud=True): --cloud's sandbox, with the same wait
        if cloud_spec == spec:
            sb, env = factory(res)
        else:
            sb, env = providers.e2b(*res) if make_cloud is None else make_cloud(*res)
        if a.fixed_wait is not None:
            env.fixed_wait_s = a.fixed_wait
        return sb, env
    bg = None
    if a.background:
        def bg(app: str) -> Env:
            return bgmod.background(app, fixed_wait_s=a.fixed_wait, confirm=confirm)
    # a background server with a cloud to use is told which tasks belong there: without this, an agent ran every task
    # on the Mac, public websites too. E2B needs its key and its package: with the key alone, every task sent there
    # failed at once and the agent ran it on the Mac instead
    cloud_ready = make_cloud is not None or bool(config.load().e2b_key and _has_e2b())
    cloud_about = CLOUD_ABOUT if a.background and cloud_ready else ""
    try:
        server = build_server(factory, about=providers.about("background" if a.background else spec), record=a.record,
                              image_format=a.image_format, background=bg, max_requests_per_task=a.max_requests_per_task,
                              allowed_apps=tuple(a.allow_app) if a.allow_app else None,
                              cloud_factory=cloud, max_tasks=a.max_tasks, cloud_about=cloud_about,
                              own_screen=selected == "screen")
    except ValueError as e:
        ap.error(str(e))
    _exit_on_hangup(getattr(server, "close_left", lambda: None))
    server.run()
    return 0


def _exit_on_hangup(close: Callable[[], None]) -> None:
    """On SIGTERM or SIGHUP, close the open desktops and exit. Python dies on them without running atexit, which left
    each open Docker desktop running for good and each E2B one billing for its hour. MCP clients send SIGTERM to a
    server that does not exit when they close its stdin, and a closed terminal sends SIGHUP. The exit is immediate
    because a normal one waits for the thread reading stdin, which a client that keeps stdin open never ends. The
    closing runs on a thread of its own: the handler interrupts the main thread, which may hold a lock it needs."""
    import signal

    stopping = threading.Lock()

    def stop(code: int) -> None:
        try:
            close()
        finally:
            os._exit(code)

    def leave(signum, frame):
        if stopping.acquire(blocking=False):  # a second signal while closing changes nothing
            threading.Thread(target=stop, args=(128 + signum,), daemon=True).start()
    for name in ("SIGTERM", "SIGHUP"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), leave)

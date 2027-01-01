"""Opening and closing desktops: desktop_open (a sandbox, this screen, or one Mac app's window in the
background, with a url or app started first) and desktop_close."""
from __future__ import annotations

import inspect
import re
import shlex
import subprocess
import sys
import threading
import time
import uuid
from contextlib import ExitStack
from typing import Any

from legato import config, providers
from legato.desktops.background import mac as bgmac
from legato.desktops.background import BUNDLE_ID
from legato.desktops.env import PowerShellEnv
from legato.desktops.settle import Waiter, digest
from legato.desktops.visual_wait import LAUNCH_RULE
from legato.mcp_server.base import OPEN_RETURN, ToolError, _said, open_result
from legato.mcp_server.state import Desktops, ask_first
from legato.tools import local_shell

PAGE_RULE = {"page": {"floor": 0.1, "quiet": 0.3, "min_same": 2}}       # a page already loaded: until it is drawn


def launch_command(platform: str, url: str | None = None, app: str | None = None) -> str:
    """The shell command that opens `url` (in the default browser) or starts `app`, without waiting for it. `app` is
    an app name on macOS (open -a) and a command elsewhere. `platform`: "darwin", "win32" (PowerShell, which is what
    Legato's shell runs there) or anything else for Linux."""
    if platform == "darwin":
        return f"open -a {shlex.quote(app)}" + (f" {shlex.quote(url)}" if url else "") if app else f"open {shlex.quote(url or '')}"
    if platform == "win32":
        # PowerShell: Start-Process, as cmd's `start` is not there. Its single quotes are ' and the curly ‘ ’ ‚ ‛,
        # and any of them doubled is a literal one, so each is doubled
        q = "'" + re.sub("([\u0027\u2018\u2019\u201a\u201b])", r"\1\1", url or "") + "'"
        return f"Start-Process {app}" + (f" {q}" if url else "") if app else f"Start-Process {q}"
    if app:
        return f"nohup {app}" + (f" {shlex.quote(url)}" if url else "") + " >/dev/null 2>&1 &"
    q = shlex.quote(url or "")
    return f"(xdg-open {q} || firefox-esr {q} || firefox {q}) >/dev/null 2>&1 &"


def wait_for_launch(screenshot, before: str, appear_s: float = 10.0) -> None:
    """Wait until the screen differs from the frame digest `before` (the app's window appeared), then until it holds
    still. Gives up after `appear_s` with no change: the app may have been open already."""
    t = time.monotonic()
    while time.monotonic() - t < appear_s:
        if digest(screenshot()) != before:
            Waiter(screenshot, LAUNCH_RULE).settle("launch", cap_s=10.0, poll_s=0.15)
            return
        time.sleep(0.15)


MAX_PIXELS = 3840 * 2160                  # desktop_open's largest desktop, 4K


def register(srv: Any, st: Desktops, *, delegate: bool, first_call: str) -> None:
    """desktop_open (st.open, which desktop_run_task opens with), st.open_cloud (a fresh desktop from st.cloud,
    whatever this server's desktop is), and desktop_close (st.close)."""
    desks, starting, releasing, keep, shot = st.desks, st.starting, st.releasing, st.keep, st.shot
    factory, background, allowed_apps = st.factory, st.background, st.allowed_apps
    configured, allowed, default_app = st.configured, st.allowed, st.default_app

    def desktop_open(width: int | None = None, height: int | None = None, url: str | None = None,
                     app: str | None = None, user_agreed: bool = False) -> Any:
        """Operate a GUI yourself with Legato computer use. Open the requested app or URL on the configured desktop
        and get its first screenshot and desktop_id. Use that ID with desktop_act to click, type or scroll.
        Direct control needs no Legato model key. width and height size a new sandbox, up to 3840x2160 pixels. On
        macOS, app takes an app name. On Linux and Windows it takes a command. If the app fails to start, the error
        includes the open ID. user_agreed=True: only when a cloud task failed and the user then said yes to using their
        own computer."""
        if background is not None:
            return open_background(url, app)
        return open_sandbox(factory, width, height, url, app)

    def open_sandbox(make: Any, width: int | None, height: int | None, url: str | None, app: str | None) -> Any:
        asked = (width, height) if width or height else None
        width, height = width or 1280, height or 800
        if width < 1 or height < 1 or width * height > MAX_PIXELS:
            raise ToolError(f"a desktop can be at most {MAX_PIXELS:,} pixels (3840x2160) and at least 1x1, not "
                            f"{width}x{height}: each screenshot grows with it and a much bigger one fills the "
                            "model's context")
        sb, env = make((width, height))
        with ExitStack() as opening:
            opening.callback(providers.close, sb)
            starting[id(sb)] = sb
            opening.callback(starting.pop, id(sb), None)
            did = uuid.uuid4().hex[:12]
            d = {"sb": sb, "env": env, "wh": (width, height), "opened": time.time(), "frame_lock": threading.Lock()}
            note, started, failed = "", None, None
            if url or app:
                if not callable(getattr(env, "shell", None)):
                    note = " (this desktop has no shell, so url and app were not opened)"
                    failed = "this desktop has no shell, so url and app were not opened"
                else:
                    platform = sys.platform if env.shell is local_shell else "win32" if isinstance(env, PowerShellEnv) else "linux"
                    before = digest(env.observe().screenshot)
                    t = time.monotonic()
                    launch = launch_command(platform, url, app)
                    ask_first(env, launch)                       # `app` is a command line on Windows and Linux
                    out = env.shell(launch, 30.0)
                    if not out.rstrip().endswith("[exit 0]"):
                        failed = " ".join(out.split())           # PowerShell says why first, bash last
                        failed = failed if len(failed) <= 500 else failed[:300] + " ... " + failed[-150:]
                        note = f" (NOT started: starting {app or url} failed, so the desktop is as it was: {failed})"
                    else:
                        wait_for_launch(lambda: env.observe().screenshot, before)
                        note = f" (started {app or url} in {time.monotonic() - t:.1f} s)"
                        started = app or url
            img = shot(d)
            w, h = d["wh"]
            if asked and (w, h) != (width, height):
                note += f" (its size is {w}x{h}, not the {width}x{height} asked for: this desktop's size is its own)"
            keep(did, "open", d["png"], state=d, width=w, height=h, url=url, app=app)
            result = open_result(f"desktop_id: {did} ({w}x{h}){note}", img,
                               {"desktop_id": did, "width": w, "height": h, "started": started, "start_error": failed}, env)
            with releasing:                 # in desks or in starting, never neither, for close_left
                desks[did] = d
                starting.pop(id(sb), None)
            opening.pop_all()
            return result

    desktop_open.__annotations__["return"] = OPEN_RETURN
    open_description = inspect.getdoc(desktop_open)
    srv.tool(description=open_description if delegate else f"{first_call}\n{open_description}")(st.consent.tool(
        _said(desktop_open), lambda a: f"Open {a['url'] or a['app'] or 'a window'}"))

    def open_background(url: str | None, app: str | None) -> Any:
        if allowed_apps is not None:
            target = app or default_app
            # Use the identity approved at startup even if the name resolves differently later.
            bid = configured.get(target.casefold(), target)
            if not BUNDLE_ID.fullmatch(bid):
                bid = bgmac.bundle_id_for_name(target)
            if not bid or bid.casefold() not in allowed:
                raise ToolError(f"Background app {target!r} is not allowed. Allowed apps: {', '.join(allowed.values())}")
            app = allowed[bid.casefold()]
            if url and url.startswith("-"):
                raise ToolError("Expected a URL, received an option")
        elif not app:
            app = config.pick_app("")                       # the saved app, else the browser
        try:
            env = background(app)                           # a window of its own: the person's stay as they are
            with ExitStack() as opening:
                close = getattr(env, "close", None)
                if callable(close):
                    opening.callback(close)
                    starting[id(close)] = close
                    opening.callback(starting.pop, id(close), None)
                if url:
                    env.open_url(url)
                    Waiter(lambda: env.observe().screenshot, PAGE_RULE).settle("page", cap_s=5.0, poll_s=0.1)
                did = uuid.uuid4().hex[:12]
                d = {"sb": close, "env": env, "wh": (0, 0), "opened": time.time(), "frame_lock": threading.Lock()}
                img = shot(d)
                w, h = d["wh"]
                what = env.describe() if hasattr(env, "describe") else f"{app}'s window"
                keep(did, "open", d["png"], state=d, width=w, height=h, url=url, app=app, window=what)
                result = open_result(
                    f"desktop_id: {did} ({w}x{h}): {what}, worked in the background; the person's other windows are left "
                    "alone. Coordinates are pixels of this window. If a page looks blank, desktop_read with include_points=true "
                    "returns control centers. Clicks press, focus or select what is under them; "
                    "drags and clicks on nothing pressable are not possible here, so use the keyboard for those.", img,
                    {"desktop_id": did, "width": w, "height": h, "started": url or app, "start_error": None}, env)
                with releasing:
                    desks[did] = d
                    starting.pop(id(close), None)
                opening.pop_all()
                return result
        except (RuntimeError, OSError, subprocess.SubprocessError) as e:
            raise ToolError(f"could not open {app} in the background: {e}") from None

    st.open = desktop_open
    st.open_cloud = lambda: open_sandbox(st.cloud, None, None, None, None)


def register_close(srv: Any, st: Desktops) -> None:
    """desktop_close (st.close), registered last, as the last tool a client is given."""
    keep = st.keep

    @srv.tool()
    @_said
    def desktop_close(desktop_id: str) -> str:
        """Stop a desktop. In the background, the window desktop_open(url=...) opened is closed; the app stays."""
        d = st.take(desktop_id)
        if d is None:
            return f"no open desktop {desktop_id!r}"
        try:
            keep(desktop_id, "close", None, state=d)
        finally:
            providers.close(d["sb"])
        return f"closed {desktop_id} after {time.time() - d['opened']:.0f} s"

    st.close = desktop_close

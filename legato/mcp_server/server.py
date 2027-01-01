"""build_server: the MCP server, its instructions, and the tool groups registered on it in order."""
from __future__ import annotations

from typing import Any, Callable

from legato import config, providers
from legato._version import __version__
from legato.desktops.background import mac as bgmac
from legato.desktops.background import BUNDLE_ID
from legato.desktops.env import Env
from legato.mcp_server import open_close, run_task, screen, shell
from legato.mcp_server.base import _Server
from legato.mcp_server.state import Desktops
from legato.mcp_server.tasks import MAX_RUNNING


def e2b_factory(resolution: tuple[int, int]):
    return providers.e2b(*resolution)


def build_server(factory: Callable[[tuple[int, int]], tuple[Any, Env]] = e2b_factory, about: str = "",
                 record: str | None = None, image_format: str = "jpeg",
                 background: Callable[[str], Env] | None = None, allowed_apps: tuple[str, ...] | None = None,
                 max_requests_per_task: int | None = None,
                 cloud_factory: Callable[[tuple[int, int]], tuple[Any, Env]] = e2b_factory,
                 max_tasks: int = MAX_RUNNING, cloud_about: str = "", own_screen: bool = False) -> _Server:
    """The MCP server. `factory(resolution)` returns (sandbox, env); the default starts an E2B desktop. `about` tells
    the agent what kind of desktop it gets. With `record`, every screenshot the agent gets is saved under
    record/<desktop_id>/, with a log.jsonl of the actions. `image_format`: "jpeg" (default) or "png" for the
    screenshots the agent gets; recordings stay PNG. With `background(app) -> Env`, desktop_open works in one app's
    window in the background (macOS, `legato.desktops.background`). allowed_apps accepts app names or bundle IDs.
    The first becomes the default and desktop_shell is unavailable. max_requests_per_task sets the server owner's
    ceiling on model HTTP attempts for each desktop_run_task invocation. `cloud_factory(resolution)` is where
    desktop_run_task(cloud=True) gets a fresh desktop, whatever `factory` is; the default starts an E2B desktop.
    max_tasks: how many desktop_run_task(wait=False) tasks run at once (5). `cloud_about` tells the agent which
    tasks to run with cloud=True; it is said only where desktop_run_task can run one there. own_screen: `factory` is
    this computer's screen. There, as with `background`, a task needs the person's yes after a cloud task failed."""
    if max_requests_per_task is not None and (type(max_requests_per_task) is not int or max_requests_per_task < 0):
        raise ValueError("max_requests_per_task must be a nonnegative integer")
    if type(max_tasks) is not int or max_tasks < 1:
        raise ValueError("max_tasks must be a positive integer")
    if image_format not in ("jpeg", "png"):
        raise ValueError("image_format must be 'jpeg' or 'png'")
    try:
        delegate = max_requests_per_task != 0 and config.resolve().missing() is None
    except ValueError:  # a fresh install can drive the desktop directly
        delegate = False
    if delegate:
        first_call = ("Start a GUI task with desktop_run_task(task=...) using the user's goal. "
                      "Pass an existing desktop_id when continuing there.")
        if background is not None:
            first_call += " For a specific Mac app, open it with desktop_open(app=...) and delegate on that ID."
    else:
        first_call = ("Start a GUI task with desktop_open, passing the requested app or URL when known. "
                      "Use desktop_act on that desktop_id.")
    shell_hint = ("desktop_shell runs a command on the desktop's computer: use it to start apps, read and write "
                  "files and check results, which is faster than the screen. A window started that way takes a "
                  "moment: desktop_wait waits for it.")
    if allowed_apps is not None:
        if background is None:
            raise ValueError("--allow-app requires a macOS background desktop")
        if not allowed_apps:
            raise ValueError("--allow-app needs an installed app name or a bundle identifier")
        configured = {}
        for app in allowed_apps:
            name = app.strip()
            bid = name
            if name and not BUNDLE_ID.fullmatch(name):
                bid = bgmac.bundle_id_for_name(name)
            if not bid or not BUNDLE_ID.fullmatch(bid):
                raise ValueError(f"--allow-app could not resolve {app!r}. Use an installed app name or bundle identifier.")
            configured[name.casefold()] = bid
        allowed = {bid.casefold(): bid for bid in configured.values()}
        default_app = next(iter(configured.values()))
        shell_hint = (f"Allowed background apps: {', '.join(allowed.values())}. The default is {default_app}. "
                      "Use desktop_open with an allowed app name or bundle identifier.")
    srv = _Server("legato", instructions=(
        "Use Legato by default for computer use on this desktop: operating an app, clicking through a form, or "
        f"checking what is on screen. Follow the user's choice of tool or desktop. {first_call} "
        "Reuse an open desktop for follow-up actions. Close desktops you opened when finished. "
        "desktop_act uses pixel coordinates of the latest screenshot and returns as soon as the screen "
        "has settled, so there is no need to wait or take extra screenshots. For an independently updating panel, "
        "desktop_wait(until='change', region=...) returns its first visible change. Inspect the image before acting. "
        f"{shell_hint} desktop_read gives a "
        "window's text without a screenshot (a Mac background window, a Windows screen, or a desktop with a reader)."
        + (" " + about if about else "")
        + (" " + cloud_about if cloud_about and delegate and allowed_apps is None else "")))
    for low in (getattr(srv, "_lowlevel_server", None), getattr(srv, "_mcp_server", None)):
        if low is not None:
            low.version = __version__             # serverInfo.version, which the library leaves empty
    here = ("It works in a window of its own, in the background." if background is not None else
            "It moves your real mouse and keyboard." if own_screen else None)
    st = Desktops(factory, record, image_format, background, allowed_apps, cloud_factory, max_tasks, here)
    if allowed_apps is not None:
        st.configured, st.allowed, st.default_app = configured, allowed, default_app
    open_close.register(srv, st, delegate=delegate, first_call=first_call)
    screen.register(srv, st)
    shell.register(srv, st)
    run_task.register(srv, st, first_call=first_call, max_requests_per_task=max_requests_per_task)
    open_close.register_close(srv, st)

    import atexit
    atexit.register(st.close_left)
    srv.close_left = st.close_left              # for tests
    return srv

"""Legato as an MCP server: give any agent (Claude Code, Codex, Cursor, your own) a computer, with Legato's wait
for the screen after every action.

    legato setup                                   # adds it to the coding agents it finds, with your desktop
    claude mcp add legato -- legato mcp            # by hand: the desktop legato setup saved (on a Mac, default:
                                                   # one app's window in the background, so you keep the Mac)
    claude mcp add legato -- legato mcp --sandbox docker   # a desktop container (needs Docker)
    claude mcp add legato -- legato mcp --local            # this computer's whole screen
    claude mcp add legato -- legato mcp --sandbox my_desktop.py:desktop   # your own sandbox (docs/sandboxes.md)

Tools:
- desktop_open: open a desktop and return its first screenshot. With url or app, it starts that first and returns
  once its window has drawn.
- desktop_act: click, type, press keys, scroll or drag. The tool returns once the screen has stopped changing, with
  the new screenshot. Coordinates are pixels of the last screenshot.
- desktop_screenshot: the current screen.
- desktop_read: the window's text as an outline, to check what it says without a screenshot: in the background on
  a Mac (its Accessibility tree) and on a Windows screen (the foreground window, UI Automation).
- desktop_wait: wait until given text is in the window, or until the screen has changed and holds still.
- desktop_focus: bring a window to the front by its title or app name, instead of clicking the taskbar or dock.
- desktop_verify: which exact strings the window's text (or a file) has, and the close misses (KSTR for KSTL).
- desktop_shell: run a shell command on the desktop's computer and get its output and exit code.
- desktop_run_task: hand a whole task to Legato's own agent (your saved model, or one you name) and get back its
  report and the final screen; with requirements, each one's status and evidence.
- desktop_close: stop the desktop.
"""
from __future__ import annotations

import argparse
import inspect
import functools
import logging
import math
import os
import re
import shlex
import subprocess
import threading
import sys
import time
import uuid
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Callable, Literal, NoReturn

from pydantic import StrictInt
from typing_extensions import NotRequired, TypedDict

from legato.actions import ALIASES, KINDS, Action, norm_keys
from legato.env import Env, Obs, PowerShellEnv
from legato.harness import RunResult, _Limits
from legato.requirements import check_strings
from legato.safety import Denied, Stopped, Unavailable, shell_risk
from legato.settle import Waiter, digest
from legato.tools import local_shell
from legato.visual_wait import LAUNCH_RULE, VisualWaitArgumentError, wait_visual

try:                                   # mcp >= 2
    from mcp.server.mcpserver import Image
    from mcp.server.mcpserver import MCPServer as _Server
    from mcp.server.mcpserver.exceptions import ToolError
except ImportError:                    # mcp 1.x
    try:
        from mcp.server.fastmcp import FastMCP as _Server
        from mcp.server.fastmcp import Image
        from mcp.server.fastmcp.exceptions import ToolError
    except ImportError as e:           # pragma: no cover
        raise ImportError('the MCP server needs the mcp package: pip install "legatolabs[mcp]"') from e
try:                                   # mcp >= 1.9; clients that skip prompts for tools that only look honor it
    from mcp.types import ToolAnnotations
    _LOOKS: dict[str, Any] = {"annotations": ToolAnnotations(readOnlyHint=True)}
except ImportError:                    # pragma: no cover
    _LOOKS = {}


def _said(fn):
    """The tool's failure with its reason, for the client: the MCP library shows the model only "Error executing tool
    <name>" for any exception but ToolError, and the reason (a window that can't be captured, an app that won't open)
    stays in the server's log."""
    @functools.wraps(fn)
    def tool(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except ToolError:
            raise
        except (RuntimeError, OSError, subprocess.SubprocessError, ImportError) as e:
            raise ToolError(f"{fn.__name__} failed: {e}") from None
    return tool


def _cancellable_tool(fn):
    """Run polling work off the server loop so incoming cancellations reach its worker."""
    handler = _said(fn)
    if NEW_MCP:
        return handler

    import anyio

    @functools.wraps(fn)
    async def legacy_tool(*args, **kwargs):
        try:
            return await anyio.to_thread.run_sync(functools.partial(handler, *args, **kwargs))
        finally:
            # SDK 1 already answered a cancelled request. A second reply closes its session.
            await anyio.lowlevel.checkpoint_if_cancelled()
    return legacy_tool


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


def ask_first(env: Any, command: str) -> None:
    """On this computer, a risky command runs only with the yes of the desktop's confirm: under `legato mcp`
    nobody can answer, so it is refused unless the server was started with --yes. Other desktops run it."""
    from legato.local import LocalEnv
    if not isinstance(env, LocalEnv):
        return
    why = shell_risk(command)
    confirm = getattr(env, "confirm", None)
    if why and confirm is not None and not confirm(f"run this command, which {why}: {command}"):
        raise ToolError(f"Not run: this command {why}, and risky commands are refused here, since nobody at this "
                        "computer can be asked. Ask the user: they can allow them by starting `legato mcp --yes`.")


def wait_for_launch(screenshot, before: str, appear_s: float = 10.0) -> None:
    """Wait until the screen differs from the frame digest `before` (the app's window appeared), then until it holds
    still. Gives up after `appear_s` with no change: the app may have been open already."""
    t = time.monotonic()
    while time.monotonic() - t < appear_s:
        if digest(screenshot()) != before:
            Waiter(screenshot, LAUNCH_RULE).settle("launch", cap_s=10.0, poll_s=0.15)
            return
        time.sleep(0.15)


class RequirementOutput(TypedDict):
    """One of desktop_run_task's requirements at the end of the run."""
    id: str
    text: str
    values: dict[str, str]
    status: str               # todo, doing, done, verified or cancelled
    evidence: str             # for verified: what the agent read back
    cancelled_by: str         # for cancelled: the instruction that cancelled it


class RunTaskOutput(TypedDict):
    """desktop_run_task's structured result, for a client to branch on."""
    status: str               # done, failed, max_steps, max_requests, timeout, cancelled, stopped or error
    answer: str               # what the agent said at the end ("" if nothing)
    seconds: float            # how long the run took
    steps: int                # model turns
    error: str | None         # why it failed, for error and timeout
    cost_usd: float | None    # what the model calls cost, where the provider reports it (OpenRouter does)
    stats: dict               # switch_only_s, shell_timeouts, per_app_s, undo_bursts (RunResult.stats)
    desktop_id: NotRequired[str]  # a new sandbox to collect results from and close
    requirements: NotRequired[list[RequirementOutput]]   # with requirements: each one at the end
    refused_done: NotRequired[int]          # done calls refused while a requirement was not verified
    unverified: NotRequired[list[str]]      # ids of the requirements neither verified nor cancelled


class OpenOutput(TypedDict):
    """desktop_open's structured result."""
    desktop_id: str           # for every other tool
    width: int                # the desktop's real size in pixels, which may not be the size asked for
    height: int
    started: str | None       # the url or app that was started first, if one was asked for and it started
    start_error: str | None   # why the url or app did not start; the desktop is open all the same
    warnings: NotRequired[list[str]]       # runtime conditions that affect subsequent input


FAILED = ("failed", "timeout", "error")       # statuses reported as a failed tool call (isError)
NEW_MCP = _Server.__module__.startswith("mcp.server.mcpserver")    # mcp 2: a tool can return its own CallToolResult
if NEW_MCP:
    from typing import Annotated

    from mcp.types import CallToolResult, TextContent
    RUN_RETURN: Any = Annotated[CallToolResult, RunTaskOutput]
    OPEN_RETURN: Any = Annotated[CallToolResult, OpenOutput]
else:                                         # mcp 1: text and the screenshot, as before
    RUN_RETURN = OPEN_RETURN = list


def _task_result(res: RunResult, img: Any, desktop_id: str | None = None) -> Any:
    answer = f"answer: {res.answer}\n" if res.answer else ""
    desktop = f"desktop_id: {desktop_id}\nCall desktop_close after collecting your results.\n" if desktop_id else ""
    text = f"status: {res.status}\n" + desktop + answer + res.report() + "\nactions: " + "; ".join(res.actions[-20:])
    cost = (getattr(res, "usage", None) or {}).get("cost_usd")
    out = {"status": res.status, "answer": res.answer, "seconds": round(res.wall_s, 2), "steps": res.steps,
           "error": res.error, "cost_usd": round(cost, 6) if cost else None,
           "stats": dict(getattr(res, "stats", None) or {})}
    if desktop_id:
        out["desktop_id"] = desktop_id
    if res.requirements:
        items = [{k: str(r.get(k) or "") for k in ("id", "text", "status", "evidence", "cancelled_by")} |
                 {"values": dict(r.get("values") or {})} for r in res.requirements]
        unverified = [r["id"] for r in items if r["status"] not in ("verified", "cancelled")]
        out.update(requirements=items, refused_done=res.refused_done, unverified=unverified)
        text += (f"\nrefused done: {res.refused_done}\nunverified: {', '.join(unverified) or 'none'}" +
                 "".join(f"\n- {r['id']} [{r['status']}] {r['text']}" + (f" (evidence: {r['evidence']})" if
                         r["evidence"] else "") for r in items))
    return run_result(text, img, out)


def seed_requirements(items: list[str | dict] | None) -> list[dict]:
    """desktop_run_task's requirements as items for legato.requirements: a string is an item's text, with ids R1, R2,
    ... where none is given."""
    out = []
    for i, r in enumerate(items or [], 1):
        r = {"text": r} if isinstance(r, str) else dict(r) if isinstance(r, dict) else None
        if r is None or not str(r.get("text") or r.get("id") or "").strip():
            raise ToolError(f"requirement {i} needs a text: a string, or an object with id, text and values")
        r.setdefault("id", f"R{i}")
        r["id"] = str(r["id"] or f"R{i}")
        out.append(r)
    if len({r["id"] for r in out}) != len(out):
        raise ToolError("two requirements have the same id")
    return out


_RUNS = re.compile(r"<([wa]:rPr)\b[^>]*(?<!/)>.*?</\1>|<[wa]:rPr\b[^>]*/>|</?(?:w:r|w:t|a:r|a:t|text:span)(?:\s[^>]*)?/?>",
                   re.S)     # a styled run's own tags: a word split into runs reads as one word


def file_text(data: bytes) -> str:
    """A file's text: an Office or OpenDocument file's XML text with the tags taken out, else the bytes decoded."""
    import html
    import io
    import zipfile
    if data[:2] == b"PK":
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                parts = sorted(n for n in z.namelist() if n.endswith(".xml") and not n.startswith(("[", "_rels")))
                return "\n".join(html.unescape(re.sub(r"<[^>]+>", " ", re.sub(_RUNS, "", z.read(n).decode(
                    "utf-8", "replace")))) for n in parts)
        except zipfile.BadZipFile:
            pass
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16", "replace")
    return data.decode("utf-8", "replace")


def run_result(text: str, img: Any, out: dict) -> Any:
    """desktop_run_task's reply: the report as text (older clients read that), the final screen, and `out` as
    structured content; a run that failed, timed out or errored is marked as an error (isError), so a client sees it
    without reading the text. With mcp 1, the text and the screen only."""
    if not NEW_MCP:
        return [text] + ([img] if img is not None else [])
    content = [TextContent(type="text", text=text)] + ([img.to_image_content()] if img is not None else [])
    return CallToolResult.model_validate({"content": content, "structuredContent": out,
                                          "isError": out["status"] in FAILED})


def open_result(text: str, img: Any, out: dict, env: Env) -> Any:
    """desktop_open's reply: the id and size as text, the first screen, and `out` as structured content; a url or
    app that did not start marks it as an error (isError), with the desktop's id still there. With mcp 1, the text
    and the screen only."""
    from legato.local import LocalEnv
    warnings = env.permission_warnings() if isinstance(env, LocalEnv) else []
    if warnings:
        out["warnings"] = warnings
        text += "\n" + "\n".join(warnings)
    if not NEW_MCP:
        return [text, img]
    return CallToolResult.model_validate({"content": [TextContent(type="text", text=text), img.to_image_content()],
                                          "structuredContent": out, "isError": bool(out["start_error"])})


def no_key(choice: Any = None) -> str:
    """desktop_run_task's message when it has no model key: an MCP client starts the server with its own
    environment, often without the shell's keys, so "run legato setup" alone misleads. With the model that was
    chosen (a legato.config.Choice): the key it needs, and the providers this server has a key for, by name."""
    from legato import config
    direct = "To use this desktop with your own model, call desktop_open (or reuse its desktop_id) and desktop_act."
    if choice is None or not choice.key_env:
        return (f"{direct} No model for desktop_run_task: no model key in this server's environment: add it (OPENROUTER_API_KEY, "
                "ANTHROPIC_API_KEY, OPENAI_API_KEY or another provider's) to your MCP client's `env` for this server, "
                "or run `legato setup` to save one")
    name = config.provider_name(choice.provider) or choice.base_url
    save = (f"legato setup --add-key {choice.provider}" if choice.provider in config.KEYED and choice.cfg.model
            else "legato setup")
    has = [p for p in choice.cfg.keys_found() if p != choice.provider]
    return (f"{direct} No model for desktop_run_task: no key for {name} ({choice.model}) in this server's environment: add "
            f"{choice.key_env} to your MCP client's `env` for this server, or run `{save}` to save one"
            + (f". It has a key for: {', '.join(has)}" if has else ""))


def windows_screen(env: Any) -> bool:
    """Is `env` this computer's own screen, on Windows? (Its shell is then PowerShell, with UI Automation.)"""
    return sys.platform == "win32" and getattr(env, "shell", None) is local_shell


def e2b_factory(resolution: tuple[int, int]):
    from legato import providers
    return providers.e2b(*resolution)


def to_image(png: bytes, image_format: str = "jpeg", quality: int = 85, *, desktop: dict | None = None) -> Image:
    """A screenshot for the agent: JPEG by default (the same pixels in about a fifth of the bytes, as the harness
    sends), PNG as it came with image_format="png" or when Pillow can't read it."""
    if image_format == "jpeg":
        cacheable = desktop is not None and type(png) is bytes
        previous = desktop.get("last_jpeg") if cacheable else None
        if previous is not None and previous[0] == quality and previous[1] == png:
            return Image(data=previous[2], format="jpeg")
        try:
            import io

            from PIL import Image as PILImage
            buf = io.BytesIO()
            PILImage.open(io.BytesIO(png)).convert("RGB").save(buf, format="JPEG", quality=quality)
            encoded = buf.getvalue()
            if cacheable:
                # A fresh capture produced the same immutable PNG. Only reuse the conversion.
                desktop["last_jpeg"] = quality, png, encoded
            return Image(data=encoded, format="jpeg")
        except Exception:  # noqa: BLE001 - never fail an action over the encoding
            pass
    return Image(data=png, format="png")


MAX_PIXELS = 3840 * 2160                  # desktop_open's largest desktop, 4K


def build_server(factory: Callable[[tuple[int, int]], tuple[Any, Env]] = e2b_factory, about: str = "",
                 record: str | None = None, image_format: str = "jpeg",
                 background: Callable[[str], Env] | None = None, allowed_apps: tuple[str, ...] | None = None,
                 max_requests_per_task: int | None = None) -> _Server:
    """The MCP server. `factory(resolution)` returns (sandbox, env); the default starts an E2B desktop. `about` tells
    the agent what kind of desktop it gets. With `record`, every screenshot the agent gets is saved under
    record/<desktop_id>/, with a log.jsonl of the actions. `image_format`: "jpeg" (default) or "png" for the
    screenshots the agent gets; recordings stay PNG. With `background(app) -> Env`, desktop_open works in one app's
    window in the background (macOS, `legato.background`). allowed_apps accepts app names or bundle IDs.
    The first becomes the default and desktop_shell is unavailable. max_requests_per_task sets the server owner's
    ceiling on model HTTP attempts for each desktop_run_task invocation."""
    if max_requests_per_task is not None and (type(max_requests_per_task) is not int or max_requests_per_task < 0):
        raise ValueError("max_requests_per_task must be a nonnegative integer")
    if image_format not in ("jpeg", "png"):
        raise ValueError("image_format must be 'jpeg' or 'png'")
    from legato import config, providers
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
        from legato.background import BUNDLE_ID, bundle_id_for_name
        if background is None:
            raise ValueError("--allow-app requires a macOS background desktop")
        if not allowed_apps:
            raise ValueError("--allow-app needs an installed app name or a bundle identifier")
        configured = {}
        for app in allowed_apps:
            name = app.strip()
            bid = name
            if name and not BUNDLE_ID.fullmatch(name):
                bid = bundle_id_for_name(name)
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
        + (" " + about if about else "")))
    from legato._version import __version__
    for low in (getattr(srv, "_lowlevel_server", None), getattr(srv, "_mcp_server", None)):
        if low is not None:
            low.version = __version__             # serverInfo.version, which the library leaves empty
    desks: dict[str, dict] = {}
    starting: dict[int, Any] = {}           # started desktops whose desktop_open has not returned yet
    releasing = threading.Lock()            # held while closing what is left, and while a desktop moves into desks

    def keep(did: str, event: str, png: bytes | Path | None, *, state: dict | None = None, **detail: Any) -> None:
        if not record:
            return
        import json
        d = desks[did] if state is None else state
        d["n"] = d.get("n", 0) + 1
        folder = Path(record) / did
        folder.mkdir(parents=True, exist_ok=True)
        name = f"{d['n']:04d}-{event}.png"
        if isinstance(png, Path):
            png.replace(folder / name)            # the harness already wrote the exact frame for this turn
        elif png:
            (folder / name).write_bytes(png)
        with open(folder / "log.jsonl", "a") as f:
            f.write(json.dumps({"t": round(time.time() - d["opened"], 3), "step": d["n"], "event": event,
                                "screenshot": name if png else None, **detail}) + "\n")

    def publish_frame(d: dict, obs: Obs) -> None:
        # The caller holds the desktop's frame lock. A provider can reuse the same bytes across captures.
        d["wh"], d["png"] = (obs.width, obs.height), obs.screenshot
        d["frame_number"] = d.get("frame_number", 0) + 1

    def capture(d: dict) -> bytes:
        obs = d["env"].observe()
        with d["frame_lock"]:
            publish_frame(d, obs)
        return obs.screenshot

    def shot(d: dict) -> Image:
        return to_image(capture(d), image_format, desktop=d)

    def get(desktop_id: str) -> dict:
        if desktop_id not in desks:
            raise ToolError(f"no open desktop {desktop_id!r}; open one with desktop_open")
        return desks[desktop_id]

    def desktop_open(width: int | None = None, height: int | None = None, url: str | None = None,
                     app: str | None = None) -> Any:
        """Operate a GUI yourself with Legato computer use. Open the requested app or URL on the configured desktop
        and get its first screenshot and desktop_id. Use that ID with desktop_act to click, type or scroll.
        Direct control needs no Legato model key. width and height size a new sandbox, up to 3840x2160 pixels. On
        macOS, app takes an app name. On Linux and Windows it takes a command. If the app fails to start, the error
        includes the open ID."""
        if background is not None:
            return open_background(url, app)
        asked = (width, height) if width or height else None
        width, height = width or 1280, height or 800
        if width < 1 or height < 1 or width * height > MAX_PIXELS:
            raise ToolError(f"a desktop can be at most {MAX_PIXELS:,} pixels (3840x2160) and at least 1x1, not "
                            f"{width}x{height}: each screenshot grows with it and a much bigger one fills the "
                            "model's context")
        sb, env = factory((width, height))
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
    srv.tool(description=open_description if delegate else f"{first_call}\n{open_description}")(_said(desktop_open))

    def open_background(url: str | None, app: str | None) -> Any:
        if allowed_apps is not None:
            target = app or default_app
            # Use the identity approved at startup even if the name resolves differently later.
            bid = configured.get(target.casefold(), target)
            if not BUNDLE_ID.fullmatch(bid):
                bid = bundle_id_for_name(target)
            if not bid or bid.casefold() not in allowed:
                raise ToolError(f"Background app {target!r} is not allowed. Allowed apps: {', '.join(allowed.values())}")
            app = allowed[bid.casefold()]
            if url and url.startswith("-"):
                raise ToolError("Expected a URL, received an option")
        elif not app:
            from legato import config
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

    @srv.tool()
    @_said
    def desktop_act(desktop_id: str, action: str, x: int | None = None, y: int | None = None, text: str | None = None,
                    keys: str | None = None, direction: str | None = None, amount: int | None = None,
                    end_x: int | None = None, end_y: int | None = None,
                    observation: Literal["screenshot", "text", "immediate"] = "screenshot") -> list:
        """Act on the desktop and return the settled screen. action: click, double_click, triple_click, right_click
        (x, y); type (text); key (keys, e.g. "ctrl+s", "Return"); scroll (direction up/down/left/right, amount,
        optional x, y); drag (x, y to end_x, end_y); wait. Coordinates are pixels of the latest screenshot.
        Request observation="text" to read the resulting window in the same call. If the reader is unavailable,
        the reply includes the settled screenshot. For continuously moving scenes on a local screen or a direct
        input provider, observation="immediate" captures once after dispatch. This frame can precede the
        application's reaction. Inspect again before repeating an input whose effect is unclear."""
        d = get(desktop_id)
        kind = ALIASES.get(action.strip().lower(), action.strip().lower())
        if kind not in KINDS or kind in ("done", "fail"):
            raise ToolError(f"unknown action {action!r}")
        if kind in ("click", "double_click", "triple_click", "right_click", "drag") and (x is None or y is None):
            raise ToolError(f"{kind} needs x and y")
        if kind == "drag" and (end_x is None or end_y is None):
            raise ToolError("drag needs end_x and end_y")
        if kind == "type" and text is None:
            raise ToolError("type needs text")
        if kind == "key" and not (keys and keys.strip()):
            raise ToolError("key needs keys, such as Return or ctrl+s")
        if kind == "scroll":
            if direction is not None and direction not in ("up", "down", "left", "right"):
                raise ToolError("scroll direction must be up, down, left or right")
            if amount is not None and amount <= 0:
                raise ToolError("scroll amount must be positive")
            if (x is None) != (y is None):
                raise ToolError("scroll coordinates need both x and y")
        a = Action(kind, x=x, y=y, x2=end_x, y2=end_y, text=text, keys=norm_keys(keys) if keys else None,
                   direction=direction, amount=amount)
        act = d["env"].act
        if observation == "immediate":
            if kind == "wait":
                raise ToolError("Use desktop_screenshot for a fresh frame without input.")
            if "settle" not in inspect.signature(act).parameters:
                raise ToolError("This desktop does not support immediate observation. Use a settled screenshot.")
        t = time.monotonic()
        try:
            obs = act(a, settle=False) if observation == "immediate" else act(a)
        except Stopped as e:
            raise ToolError(f"The person at this computer stopped the agent ({e}). Do not act again until they "
                            "ask you to.") from None
        except Unavailable as e:
            raise ToolError(f"Not run: this desktop can't do that ({e}).") from None
        except Denied as e:
            from legato import safety
            if getattr(d["env"], "confirm", None) is safety.deny:      # nobody at the server's terminal to ask
                raise ToolError(f"Not run: risky actions are refused here, since nobody at this computer can be "
                                f"asked ({e}). Ask the user: they can allow them by starting `legato mcp --yes`.") \
                    from None
            raise ToolError(f"Not run: the person at this computer did not allow it ({e}).") from None
        with d["frame_lock"]:
            publish_frame(d, obs)
        last = d["env"].last
        note = (f"{a.describe()}: done in {time.monotonic() - t:.2f} s "
                f"(waited {last.get('settle_s', 0.0):.2f} s for the screen)")
        if observation == "immediate":
            note = f"{a.describe()}: input sent. This is the first capture after dispatch. The app may still be drawing."
        keep(desktop_id, kind, obs.screenshot, action=a.describe(), settle_s=round(last.get("settle_s", 0.0), 3),
             **({"observation": "immediate"} if observation == "immediate" else {}))
        if observation == "text":
            # Input already ran. A reader failure must never invite the client to retry the action.
            try:
                # An optional Windows UI Automation read should not hold up the available image.
                outline = read_text(d, 8000, timeout_s=5.0)
                if outline.strip() and not outline.endswith("tree is empty; use a screenshot)"):
                    return [note + "\n" + outline[:8000]]
            except Stopped:
                return [note + "\nThe person stopped the agent during the read. Wait for them to resume."]
            except Unavailable:
                pass
            except Denied:
                return [note + "\nThe person declined the observation."]
            except Exception:
                logging.getLogger(__name__).debug("Could not read window after action", exc_info=True)
            note += "\nNo window text available. Showing the settled screenshot."
        return [note, to_image(obs.screenshot, image_format, desktop=d)]

    @srv.tool(**_LOOKS)
    @_said
    def desktop_screenshot(desktop_id: str) -> Image:
        """The current screen of an open desktop."""
        d = get(desktop_id)
        png = capture(d)
        keep(desktop_id, "screenshot", png, state=d)
        return to_image(png, image_format, desktop=d)

    def read_text(d: dict, max_chars: int, timeout_s: float = 20.0, *, include_points: bool = False) -> str:
        env = d["env"]
        reader = getattr(env, "read", None)
        if include_points:
            from legato.background import BackgroundEnv
            if isinstance(env, BackgroundEnv):
                return env.read(max_chars=max_chars, include_points=True)
            raise ToolError("include_points requires a macOS background window; omit it for this desktop")
        if callable(reader):
            return reader(max_chars=max_chars)
        if windows_screen(env):
            from legato import winread
            return winread.read(env.shell, max_chars, timeout_s=timeout_s)
        raise ToolError("desktop_read needs a reader for this desktop. Built-in readers support background mode on a Mac "
                        "(the window's Accessibility tree) and a Windows screen (the foreground window's UI Automation "
                        "tree). A custom desktop can implement read(max_chars=...). Use desktop_screenshot to see it.")

    @srv.tool(**_LOOKS)
    @_said
    def desktop_read(desktop_id: str, max_chars: int = 8000, include_points: bool = False) -> str:
        """The text of the window, without a screenshot: an outline with one line per element, such as
        `- heading "Counter"`, `- text "Count: 1"` or `- textbox "Name": "Ada" [focused]`. In a browser it is the
        page, with its title and address first. Use it to check what an app or page says (a count, a message, a
        field's value). Built-in readers support a Mac background window and the foreground window on a Windows
        screen. An attached desktop can supply read(max_chars=...). Where there is no reader, use
        desktop_screenshot or desktop_shell. On a macOS background window use include_points for control centers in
        window pixels, including when a browser screenshot is blank. max_chars bounds the returned outline (1 to 200,000)."""
        d = get(desktop_id)
        t = time.monotonic()
        text = read_text(d, min(max(int(max_chars), 1), 200_000), include_points=include_points)
        keep(desktop_id, "read", None, chars=len(text), seconds=round(time.monotonic() - t, 3))
        return text

    def desktop_wait(desktop_id: str, text: str | None = None, timeout_s: float = 10.0,
                     until: Literal["settled", "change"] = "settled", region: list[StrictInt] | None = None) -> list:
        """Wait for a page or window. With text, wait for a case-insensitive match and return matching lines as
        desktop_read sees them. Without text, wait for the screen to change from the last screenshot and hold still.
        Use until="change" for the first visible change, which can be mid-animation. Optionally watch a region
        [left, top, right, bottom] in pixels of that screenshot, excluding the right and bottom edges. Visual waits
        return the whole screenshot for inspection. timeout_s ranges from 1 to 120 seconds (default 10)."""
        d = get(desktop_id)
        if text is not None and (until != "settled" or region is not None):
            raise ToolError("text waits cannot use a region or until='change'")
        if not math.isfinite(timeout_s):
            raise ToolError("timeout_s must be finite")
        cap = min(max(float(timeout_s), 1.0), 120.0)
        with d["frame_lock"]:
            previous, frame_number = d["png"], d["frame_number"]
        from anyio.from_thread import check_cancelled

        pinned = until == "change" or region is not None

        def check_active():
            check_cancelled()
            if desks.get(desktop_id) is not d:
                raise ToolError("the desktop was closed during desktop_wait")
            if pinned and d["frame_number"] != frame_number:
                raise ToolError("another observation replaced the last screenshot during desktop_wait")

        def on_desktop(fn, *args, **kwargs):
            if NEW_MCP:
                return fn(*args, **kwargs)
            # SDK 1 opened the capture device on the server loop. Keep reads on its owning thread.
            from anyio.from_thread import run_sync
            return run_sync(functools.partial(fn, *args, **kwargs))

        t = time.monotonic()
        if text:
            want, seen = text.casefold(), ""
            wake = getattr(d["env"], "wait_for_text_change", None)
            while True:
                check_active()
                remaining = cap - (time.monotonic() - t)
                if remaining <= 0:
                    break
                try:
                    seen = on_desktop(read_text, d, 100_000, timeout_s=min(20.0, remaining))
                except RuntimeError as e:         # no window to read yet
                    seen, hit = f"(nothing: {e})", []
                else:
                    hit = [line.strip() for line in seen.splitlines() if want in line.casefold()]
                took = time.monotonic() - t
                if hit:
                    with d["frame_lock"]:
                        check_active()
                        keep(desktop_id, "wait", None, text=text, seconds=round(took, 3), found=True)
                    return [f"{text!r} is there after {took:.1f} s: {seen.splitlines()[0]}\n" + "\n".join(hit[:5])]
                if took >= cap:
                    break
                pause = min(0.3, cap - took)
                if callable(wake):
                    on_desktop(wake, pause)                 # a notification can wake a read; only the read can match
                else:
                    time.sleep(pause)
            took = time.monotonic() - t
            with d["frame_lock"]:
                check_active()
                keep(desktop_id, "wait", None, text=text, seconds=round(took, 3), found=False)
            raise ToolError(f"{text!r} was not in the window after {took:.0f} s. It reads:\n{seen[:800]}")
        env = d["env"]
        try:
            result = wait_visual(env, previous, until=until, region=region, timeout_s=cap,
                                 check_cancel=check_active, capture_on=None if NEW_MCP else on_desktop,
                                 clock=time.monotonic, sleep=time.sleep)
        except VisualWaitArgumentError as e:
            raise ToolError(str(e)) from None
        obs, status, took = result.obs, result.status, result.elapsed_s
        subject = "the watched region" if region is not None else "the screen"
        if status == "settled":
            message = f"{subject} changed and held still after {took:.1f} s"
        elif status == "unsettled":
            message = f"{subject} changed, but did not hold still long enough within {cap:g} s"
        elif status == "changed":
            message = f"{subject} changed after {took:.1f} s. The full screenshot may be mid-animation. Inspect it before acting."
        elif status == "geometry_changed":
            message = "the screenshot size changed. Inspect the new full screenshot before using coordinates."
        else:
            message = f"{subject} did not change in {took:.0f} s: it is as in your last screenshot"
        # An ordinary whole-screen wait can coexist with a preview polling desktop_screenshot.
        # If the preview published during the wait, refresh before returning, as the original waiter did.
        version = d["frame_number"]
        if not pinned and version != frame_number:
            check_active()
            obs = on_desktop(env.observe)
        with d["frame_lock"]:
            check_active()
            # If yet another frame arrived during that final capture, use the one already published.
            replaced = d["frame_number"] != version
            png = d["png"] if replaced else obs.screenshot
            img = to_image(png, image_format, desktop=d)
            check_active()
            if not replaced:
                publish_frame(d, obs)
            detail = {"until": until, "region": region, "status": status} if pinned else {}
            keep(desktop_id, "wait", png, seconds=round(took, 3),
                 changed=status != "unchanged", settled=status == "settled", **detail)
        return [message, img]

    srv.tool(**_LOOKS)(_cancellable_tool(desktop_wait))

    @srv.tool()
    @_said
    def desktop_focus(desktop_id: str, window: str) -> str:
        """Bring a window to the front by its title or app name (part of it is enough), faster and surer than
        clicking the taskbar or dock. Returns the window it focused, or the open windows when none matches. Take a
        screenshot or read before acting on it."""
        d = get(desktop_id)
        if not window.strip():
            raise ToolError("name the window: its title or app name")
        t = time.monotonic()
        said = str(d["env"].focus_window(window.strip()))
        keep(desktop_id, "focus", None, window=window, result=said[:300], seconds=round(time.monotonic() - t, 3))
        if not said.startswith("focused"):
            raise ToolError(said)
        return said

    @srv.tool(**_LOOKS)
    @_said
    def desktop_verify(desktop_id: str, expect: list[str], file: str | None = None) -> str:
        """Check that exact strings are there before saying a task is done: the window's text (what desktop_read
        reads), or with `file`, a file on the desktop's computer (text, or the text of a .docx, .xlsx, .pptx or
        OpenDocument file). Returns which are present, which are missing and, for a missing one, the close miss found
        instead (KSTR where KSTL was expected): fix that one rather than retyping from memory. Changes nothing."""
        d = get(desktop_id)
        expect = [str(e) for e in expect if str(e)]
        if not expect:
            raise ToolError("give the exact strings to look for in expect")
        t = time.monotonic()
        if file:
            haystack, where = read_file(d, file), file
        else:
            haystack, where = read_text(d, 200_000), "the window"
        got = check_strings(haystack, expect)
        keep(desktop_id, "verify", None, file=file, present=len(got["present"]), missing=len(got["missing"]),
             seconds=round(time.monotonic() - t, 3))
        lines = [f"{len(got['present'])} of {len(expect)} present in {where}"]
        lines += [f"present: {e!r}" for e in got["present"]]
        lines += [f"missing: {e!r}" + (f", close miss {got['near'][e]!r}" if e in got["near"] else "")
                  for e in got["missing"]]
        return "\n".join(lines)

    def read_file(d: dict, path: str) -> str:
        import base64
        env = d["env"]
        run = getattr(env, "shell", None)
        if allowed_apps is not None or not callable(run):
            raise ToolError("desktop_verify(file=...) needs the desktop's shell, which this desktop does not have; "
                            "verify the window's text instead")
        from legato.safety import _PRIVATE_DATA as _PRIVATE
        if _PRIVATE.search(path):               # a private file asks first, as desktop_shell would
            ask_first(env, f"cat {shlex.quote(path)}")
        if windows_screen(env) or isinstance(env, PowerShellEnv):     # the path goes in as Base64, so no quote in it can end the string
            p = base64.b64encode(path.encode()).decode()
            cmd = ("[Convert]::ToBase64String([IO.File]::ReadAllBytes("
                   f"[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{p}'))))")
        else:
            cmd = f"base64 < {shlex.quote(path)} | tr -d '\\n'"
        out = str(run(cmd, 30.0)).strip()
        m = re.search(r"\[exit ([^\]]*)\]$", out)
        if m:
            out = out[:m.start()].strip()
        try:
            if m and m.group(1) != "0":
                raise ValueError
            return file_text(base64.b64decode(out, validate=True))
        except ValueError:
            raise ToolError(f"could not read {path}: {out[:300]}") from None

    @_said
    def desktop_shell(desktop_id: str, command: str, timeout_s: float = 30.0) -> str:
        """Run a shell command on the desktop's computer and return its output (stdout and stderr) and exit code.
        Use it to start apps, read and write files and check results; it is faster than the screen. On Windows the
        shell is PowerShell; elsewhere bash. Start a GUI app in the background, or the command waits for it to exit:
        `nohup app >/dev/null 2>&1 &` (macOS, Linux), `Start-Process app` (Windows). Its window takes a moment to
        appear: call desktop_wait before looking (desktop_open's url and app wait by themselves). timeout_s: 1 to
        300."""
        from legato.tools import bash
        d = get(desktop_id)
        try:
            tool = bash(d["env"], timeout_s=min(max(float(timeout_s), 1.0), 300.0))
        except TypeError:
            raise ToolError("this desktop has no shell") from None
        ask_first(d["env"], command)
        t = time.monotonic()
        out = tool.handler({"command": command})
        keep(desktop_id, "shell", None, command=command, seconds=round(time.monotonic() - t, 3))
        return out

    if allowed_apps is None:
        srv.tool()(desktop_shell)

    def desktop_run_task(task: str, desktop_id: str | None = None, model: str | None = None,
                         provider: str | None = None, base_url: str | None = None, api_key_env: str | None = None,
                         max_steps: int = 40, timeout_s: float | None = None, max_requests: int | None = None,
                         requirements: list[str | dict] | None = None) -> Any:
        """Delegate a computer-use task to Legato's agent to operate an app, fill a form or verify a GUI workflow.
        Pass the task in plain language and an existing desktop_id to continue there. Without one, a successful
        sandbox run returns a new desktop_id. Use it to collect files or continue working, then call desktop_close.
        Local desktops opened for the task close automatically. The reply includes status, answer, report and final screen.
        Uses the configured model by default. To name one, claude-... uses Anthropic, gpt-... uses OpenAI and
        vendor/model uses OpenRouter. provider, base_url and api_key_env override the connection.
        timeout_s includes desktop startup. max_requests limits model HTTP attempts including retries.
        requirements: what must be true at the end, as strings or {id, text, values} with the exact strings it turns
        on (a name, a figure, a file name). The agent keeps them (with a planner or plan mode it cannot finish while one
        is unverified), and the reply gives each one's status and evidence, refused_done and the unverified ids."""
        start = time.monotonic()
        seeded = seed_requirements(requirements)
        if max_requests_per_task is not None:
            max_requests = max_requests_per_task if max_requests is None else min(max_requests, max_requests_per_task)
        try:
            limits = _Limits(timeout_s, max_requests=max_requests)
        except ValueError as e:
            raise ToolError(str(e)) from None
        initial = RunResult(task)
        if desktop_id:
            get(desktop_id)
        try:
            choice = config.resolve(model or None, provider=provider or None, base_url=base_url or None,
                                    api_key_env=api_key_env or None)
        except ValueError as e:                 # nothing set up, an unknown provider, a server with no model named
            raise ToolError(no_key() if "legato setup" in str(e) else f"no model for desktop_run_task: {e}") from None
        if choice.missing():
            raise ToolError(no_key(choice))
        if limits.hit(initial):
            initial.wall_s = time.monotonic() - start
            return _task_result(initial, None)
        close_after = not desktop_id
        if close_after:
            try:
                first = desktop_open()
            except (OSError, RuntimeError, subprocess.SubprocessError, ToolError):
                if limits.hit(initial):
                    initial.wall_s = time.monotonic() - start
                    return _task_result(initial, None)
                raise
            desktop_id = (first.content[0].text if NEW_MCP else first[0]).split()[1].rstrip(":")
        try:
            if limits.hit(initial):
                initial.wall_s = time.monotonic() - start
                d = get(desktop_id)
                return _task_result(initial, to_image(d["png"], image_format, desktop=d))
            from legato.local import LocalEnv
            new_sandbox = close_after and background is None and not isinstance(get(desktop_id)["env"], LocalEnv)
            res, img = run_task(desktop_id, task, choice, max_steps, limits, start, seeded)
            if allowed_apps is not None:        # the app in front may be one the client is not allowed to see
                res.stats["per_app_s"] = {}
            if new_sandbox and res.status == "done":
                result = _task_result(res, img, desktop_id)
                close_after = False             # the client now has the ID it needs to retrieve files and close
                return result
            return _task_result(res, img)
        finally:
            if close_after:
                desktop_close(desktop_id)

    def run_task(desktop_id: str, task: str, choice: Any, max_steps: int, limits: _Limits,
                 start: float, seeded: list[dict] | None = None) -> tuple[RunResult, Image | None]:
        from legato.agent import agent_for
        d = get(desktop_id)
        # A restricted server delegates with the same window actions as its MCP client.
        options = {"tools": []} if allowed_apps is not None else {}
        try:
            agent = agent_for(d["env"], model=choice.model, base_url=choice.base_url, api_key=choice.key,
                              cfg=choice.cfg, **options)
        except ValueError as e:
            raise ToolError(f"no model for desktop_run_task: {e}") from None
        if choice.key_source and hasattr(agent.client, "key_source"):  # named if the server refuses the key
            agent.client.key_source = choice.key_source
        from legato.agent import ANSWER_NOTE
        env = d["env"]
        extra: dict[str, Any] = {}
        if seeded:
            extra["requirements"] = seeded
            if getattr(agent, "planner", None) is None and not getattr(agent, "plan_mode", False):
                # this loop does not show the list at each call: the agent reads it in the task
                task += "\n\nRequirements:\n" + "\n".join(f"- {r['id']}: {r.get('text') or ''}" + (
                    f" ({', '.join(f'{k}={v}' for k, v in r['values'].items())})"
                    if isinstance(r.get("values"), dict) and r["values"] else "") for r in seeded)
        with ExitStack() as recording:
            record_dir, on_step = None, None
            if record:
                record_dir = recording.enter_context(TemporaryDirectory(dir=Path(record) / desktop_id))

                def on_step(turn, actions, timing):
                    path = timing.get("screenshot")
                    keep(desktop_id, "run_step", Path(path) if path else None, turn=turn,
                         actions=[a.describe() if a else "screenshot" for a in actions],
                         seconds={k: round(v, 3) for k, v in timing.items() if isinstance(v, float)})
            res = agent.run(task + ANSWER_NOTE, env, max_steps=max_steps, on_step=on_step, raise_desktop_errors=False,
                            timeout_s=limits.remaining(), record_dir=record_dir,
                            max_requests=limits.budget.maximum if limits.budget is not None else None, **extra)
        res.wall_s = time.monotonic() - start
        if res.status == "timeout" and limits.timeout_s is not None:
            res.error = f"the run's time limit ({limits.timeout_s:g} s) ran out"
        try:
            img = shot(d)
        except Exception:  # noqa: BLE001 - the desktop that failed the run may not give a screenshot either
            if res.status not in ("error", "timeout"):
                raise
            img = None                          # report() leads with the error
        keep(desktop_id, "run_task", d.get("png") if img is not None else None, task=task, model=agent.model,
             status=res.status, done=res.done, actions=res.actions[-50:])
        return res, img

    desktop_run_task.__annotations__["return"] = RUN_RETURN
    srv.tool(description=f"{first_call}\n{inspect.getdoc(desktop_run_task)}")(_said(desktop_run_task))

    def take_desktop(did: str) -> dict | None:
        d = desks.get(did)
        if d is not None:
            with d["frame_lock"]:
                if desks.get(did) is d:
                    return desks.pop(did)
        return None

    @srv.tool()
    @_said
    def desktop_close(desktop_id: str) -> str:
        """Stop a desktop. In the background, the window desktop_open(url=...) opened is closed; the app stays."""
        d = take_desktop(desktop_id)
        if d is None:
            return f"no open desktop {desktop_id!r}"
        try:
            keep(desktop_id, "close", None, state=d)
        finally:
            providers.close(d["sb"])
        return f"closed {desktop_id} after {time.time() - d['opened']:.0f} s"

    def close_left() -> None:
        with releasing:                     # a second caller (atexit after a signal) waits for the first to finish
            left = [(did, d["sb"]) for did in list(desks) if (d := take_desktop(did)) is not None]
            left += [("(opening)", sb) for key in list(starting) if (sb := starting.pop(key, None)) is not None]
            for did, sb in left:
                try:
                    providers.close(sb)
                except Exception:  # continue releasing other desktops if a provider fails
                    logging.getLogger(__name__).exception("Could not release desktop %s", did)

    import atexit
    atexit.register(close_left)
    srv.close_left = close_left                 # for tests
    return srv


def add_screen_options(ap: argparse.ArgumentParser) -> None:
    ap.add_argument("--record", metavar="DIR", help="save every screenshot the agent gets, with a log of its actions, "
                                                   "under DIR/<desktop_id>/")
    ap.add_argument("--max-requests-per-task", type=int, metavar="N",
                    help="send at most N model HTTP requests per desktop_run_task invocation, including retries")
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
    if options.yes:
        guest_args.append("--yes")
    command = 'exec "$HOME/.legato-vm/bin/python" -I -m legato.mac_vm ' + shlex.join(guest_args)
    args = ssh_command(options.mac_vm, command)
    os.execvp(args[0], args)


def main(argv=None) -> int:
    from legato import config, providers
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
    ap.add_argument("--allow-app", metavar="APP", action="append",
                    help="macOS background mode: allow an installed app by name or bundle identifier and disable "
                         "desktop_shell. Repeat for more apps; the first is the default for new desktops.")
    a = ap.parse_args(argv)
    if a.max_requests_per_task is not None and a.max_requests_per_task < 0:
        ap.error("--max-requests-per-task must be a nonnegative integer")
    if a.mac_vm is not None:
        if a.allow_app:
            ap.error("--allow-app requires a macOS background desktop")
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
    if spec == "local" and a.wait_scope != "screen":
        def make(w, h):  # noqa: F811 - the same desktop, with the wait on the front app's windows
            return providers.local(w, h, wait_scope=a.wait_scope)
    providers.warm(spec)                       # e.g. pull the desktop image while the agent gets going
    from legato import safety
    from legato.local import LocalEnv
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
    bg = None
    if a.background:
        def bg(app: str) -> Env:
            from legato.background import background
            return background(app, fixed_wait_s=a.fixed_wait, confirm=confirm)
    try:
        server = build_server(factory, about=providers.about("background" if a.background else spec), record=a.record,
                              image_format=a.image_format, background=bg, max_requests_per_task=a.max_requests_per_task,
                              allowed_apps=tuple(a.allow_app) if a.allow_app else None)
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

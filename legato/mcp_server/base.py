"""What every tool shares: the MCP library (versions 1 and 2), how a tool reports a failure, the structured
results of desktop_open and desktop_run_task, and a screenshot as the image the client gets."""
from __future__ import annotations

import functools
import subprocess
from typing import Any

from typing_extensions import NotRequired, TypedDict

from legato.desktops.env import Env
from legato.desktops.local import LocalEnv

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
    desktop_id: NotRequired[str]  # a new sandbox to collect results from and close (while running: its desktop)
    task_id: NotRequired[str]     # wait=False: the task, for desktop_task and desktop_task_stop
    live_url: NotRequired[str]    # wait=False, cloud=True, while it runs: a link to watch its desktop (it holds the desktop's password)
    requirements: NotRequired[list[RequirementOutput]]   # with requirements: each one at the end
    refused_done: NotRequired[int]          # done calls refused while a requirement was not verified
    unverified: NotRequired[list[str]]      # ids of the requirements neither verified nor cancelled


class TaskSummary(TypedDict):
    """One task desktop_run_task(wait=False) started, as desktop_tasks lists it."""
    task_id: str
    task: str                 # what it was asked (its first 200 characters)
    status: str               # running, or how it ended (RunTaskOutput's status)
    seconds: float            # so far, or in all
    desktop_id: str | None    # the desktop it runs on, once that is open
    error: str | None         # why it could not run
    live_url: str | None      # a cloud task's link to watch its desktop (it holds the desktop's password)


class TasksOutput(TypedDict):
    """desktop_tasks' structured result."""
    tasks: list[TaskSummary]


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
    warnings = env.permission_warnings() if isinstance(env, LocalEnv) else []
    if warnings:
        out["warnings"] = warnings
        text += "\n" + "\n".join(warnings)
    if not NEW_MCP:
        return [text, img]
    return CallToolResult.model_validate({"content": [TextContent(type="text", text=text), img.to_image_content()],
                                          "structuredContent": out, "isError": bool(out["start_error"])})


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

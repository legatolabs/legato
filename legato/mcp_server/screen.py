"""The tools that act on and look at an open desktop: desktop_act, desktop_screenshot, desktop_read,
desktop_wait, desktop_focus and desktop_verify."""
from __future__ import annotations

import functools
import inspect
import logging
import math
import time
from typing import Any, Literal

from pydantic import StrictInt

from legato import safety
from legato.actions import ALIASES, KINDS, Action, norm_keys
from legato.desktops.visual_wait import VisualWaitArgumentError, wait_visual
from legato.loop.requirements import check_strings
from legato.mcp_server.base import _LOOKS, NEW_MCP, Image, ToolError, _cancellable_tool, _said, to_image
from legato.mcp_server.state import Desktops
from legato.safety import Denied, Stopped, Unavailable


def register(srv: Any, st: Desktops) -> None:
    """desktop_act, desktop_screenshot, desktop_read, desktop_wait, desktop_focus and desktop_verify."""
    desks, keep, get, capture, publish_frame = st.desks, st.keep, st.get, st.capture, st.publish_frame
    read_text, read_file, image_format = st.read_text, st.read_file, st.image_format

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

"""Wait for a visible change while retaining the exact full observation that satisfied the wait."""
from __future__ import annotations

import io
import math
import time
from functools import partial
from dataclasses import dataclass
from typing import Callable, Literal, TypeVar

from PIL import Image

from legato.desktops.env import Env, Obs
from legato.desktops.local import LocalEnv
from legato.desktops.settle import quiet_enough


LAUNCH_RULE = {"launch": {"floor": 0.5, "quiet": 1.0, "min_same": 2}}
WaitStatus = Literal["changed", "settled", "unsettled", "unchanged", "geometry_changed"]
Box = tuple[int, int, int, int]
_T = TypeVar("_T")
# Only the stock whole-screen observer may defer its PNG encode. Guest and background
# providers can verify a console, limit capture to a window, or transform frames in observe().
_SCREEN_OBSERVE = Env.observe
_SCREEN_PNG = LocalEnv._png


@dataclass(frozen=True)
class VisualWaitResult:
    obs: Obs
    status: WaitStatus
    elapsed_s: float


class VisualWaitArgumentError(ValueError):
    """The requested wait or its region cannot be applied to the caller's last screenshot."""


def _pixel_key(png: bytes, box: Box | None, baseline_size: tuple[int, int] | None = None
               ) -> tuple[tuple[int, int], bytes] | None:
    with Image.open(io.BytesIO(png)) as image:
        return _image_key(image, box, baseline_size)


def _image_key(image: Image.Image, box: Box | None, baseline_size: tuple[int, int] | None
               ) -> tuple[tuple[int, int], bytes] | None:
    """A None key means a resize invalidated the region before it could be sampled."""
    size = image.size
    if box is not None:
        if baseline_size is not None and size != baseline_size:
            return None
        pixels = image.crop(box)
    else:
        pixels = image
    if "transparency" in pixels.info or pixels.mode in ("RGBA", "LA", "PA"):
        if pixels.mode != "RGBA":
            pixels = pixels.convert("RGBA")
        alpha = pixels.getchannel("A")
        lowest, _ = alpha.getextrema()
        if lowest < 255:
            # Keeping alpha avoids assuming a particular backdrop. Only a fully transparent
            # pixel can discard its color without changing how it composites.
            if lowest == 0:
                pixels.paste((0, 0, 0, 0), mask=alpha.point([255] + [0] * 255))
            return size, pixels.tobytes()
    if pixels.mode != "RGB":
        pixels = pixels.convert("RGB")
    return size, pixels.tobytes()


def wait_visual(env: Env, previous_png: bytes | None, *, until: str = "settled",
                region: list[int] | None = None, timeout_s: float = 10.0,
                check_cancel: Callable[[], None] | None = None,
                capture_on: Callable[[Callable[[], _T]], _T] | None = None,
                clock: Callable[[], float] = time.monotonic,
                sleep: Callable[[float], None] = time.sleep) -> VisualWaitResult:
    """Compare observations with the last delivered frame. Region bounds are right/bottom exclusive.

    The default whole-screen settle retains the existing encoded-frame comparison. A region or a
    first-change wait compares decoded color and opacity. First-change waits can finish on the first read when the
    desktop changed between the previous observation and this call.
    """
    if until not in ("settled", "change"):
        raise VisualWaitArgumentError("until must be 'settled' or 'change'")
    if not isinstance(timeout_s, (int, float)) or not math.isfinite(timeout_s) or timeout_s < 0:
        raise VisualWaitArgumentError("timeout_s must be finite and nonnegative")
    box: Box | None = None
    if region is not None:
        if not isinstance(region, list) or len(region) != 4 or any(type(n) is not int for n in region):
            raise VisualWaitArgumentError("region must contain four integers [left, top, right, bottom]")
        left, top, right, bottom = region
        if not 0 <= left < right or not 0 <= top < bottom:
            raise VisualWaitArgumentError("region must have nonnegative coordinates and positive width and height")
        box = left, top, right, bottom
    compare_pixels = until == "change" or box is not None
    if compare_pixels and previous_png is None:
        raise VisualWaitArgumentError("a previous screenshot is required for a region or first-change wait")

    start = clock()
    deadline = start + timeout_s
    if check_cancel is not None:
        check_cancel()
    # The header alone bounds a region. Leave both frames encoded until their bytes differ.
    baseline_size = None
    if box is not None and previous_png is not None:
        with Image.open(io.BytesIO(previous_png)) as image:
            baseline_size = image.size
        w, h = baseline_size
        if box[2] > w or box[3] > h:
            raise VisualWaitArgumentError(f"region must fit inside the last screenshot ({w} by {h})")
    raw_pixels = (compare_pixels and type(env) is LocalEnv and env.observe == _SCREEN_OBSERVE.__get__(env)
                  and env._shot == _SCREEN_PNG.__get__(env))
    capture = env._screen_image if raw_pixels else env.observe
    if capture_on is not None:
        capture = partial(capture_on, capture)
    previous_key = None
    first_change = last_change = None
    same = 0
    cadence = 0.05 if until == "change" else 0.15

    while True:
        if check_cancel is not None:
            check_cancel()
        capture_start = clock()
        frame = capture()
        if check_cancel is not None:
            check_cancel()
        if raw_pixels:
            capture_s = clock() - capture_start
            env.last = {"obs_s": capture_s}
            moved = True                  # Compare the live logical pixels below.
        else:
            moved = frame.screenshot != previous_png
        if moved and compare_pixels and previous_png is not None:
            key = (_image_key(frame, box, baseline_size) if raw_pixels
                   else _pixel_key(frame.screenshot, box, baseline_size))
            if key is not None and previous_key is None:
                previous_key = _pixel_key(previous_png, box)
            if check_cancel is not None:
                check_cancel()
            if key is None:
                status = "geometry_changed"
                break
            moved = key != previous_key
            previous_key = key
        if not raw_pixels:
            previous_png = frame.screenshot
        now = clock()
        if moved:
            if until == "change":
                status = "changed"
                break
            if first_change is None:
                first_change = now
            last_change, same = now, 1
        elif first_change is not None:
            same += 1
            if quiet_enough(now, first_change, last_change, same, **LAUNCH_RULE["launch"]):
                status = "settled"
                break
        remaining = deadline - now
        if remaining <= 0:
            status = "unchanged" if first_change is None else "unsettled"
            break
        sleep(min(cadence, remaining))

    if raw_pixels:
        # Encode the capture that triggered the return, including unrelated pixels outside a region.
        encode_start = clock()
        obs = Obs(env._encode_png(frame), *frame.size)
        env.last = {"obs_s": capture_s + clock() - encode_start}
        if check_cancel is not None:
            check_cancel()
    else:
        obs = frame
    return VisualWaitResult(obs, status, clock() - start)

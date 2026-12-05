"""Regression coverage for whole-frame results, region changes and deadlines on a single desktop."""
from io import BytesIO

from PIL import Image, PngImagePlugin
import pytest

from legato.desktops.env import Obs, png_size
from legato.desktops.visual_wait import wait_visual


def png(*points, size=(12, 8), note="", level=1):
    image = Image.new("RGB", size, "white")
    for xy in points:
        image.putpixel(xy, (175, 80, 21))
    data = BytesIO()
    meta = PngImagePlugin.PngInfo()
    meta.add_text("capture", note)
    image.save(data, format="PNG", compress_level=level, pnginfo=meta)
    return data.getvalue()


class Capture:
    def __init__(self, frame):
        self.frame = frame
        self.observations = []

    def observe(self):
        content = self.frame(len(self.observations))
        obs = Obs(content, *png_size(content))
        self.observations.append(obs)
        return obs


class Clock:
    def __init__(self):
        self.value = 0

    def monotonic(self):
        return self.value

    def wait(self, env, previous, **options):
        return wait_visual(env, previous, clock=self.monotonic, sleep=self.sleep, **options)

    def sleep(self, seconds):
        assert seconds > 0
        self.value += seconds


@pytest.fixture
def clock():
    return Clock()


@pytest.mark.parametrize("region", [None, [3, 1, 7, 5]])
def test_first_change_ignores_alternative_png_encoding_and_returns_that_exact_observation(clock, region):
    baseline = png()
    repacked = png(level=9, note="same pixels")
    changed = png((6, 4), note="first visible change")
    assert baseline != repacked
    env = Capture([repacked, changed].__getitem__)
    result = clock.wait(env, baseline, until="change", region=region, timeout_s=2)
    assert result.status == "changed"
    assert result.elapsed_s == clock.value
    assert 0 < clock.value <= 0.1
    assert result.obs is env.observations[-1]
    assert (result.obs.width, result.obs.height, result.obs.screenshot) == (12, 8, changed)


def test_already_present_change_returns_before_sleep_or_second_capture(clock):
    target = png((1, 2))
    env = Capture([target].__getitem__)
    result = clock.wait(env, png(), until="change", region=[1, 2, 2, 3], timeout_s=1)
    assert result.status == "changed" and result.elapsed_s == 0
    assert len(env.observations) == 1 and result.obs.screenshot == target


def test_motion_on_exclusive_right_and_bottom_edges_does_not_wake(clock):
    baseline = png()
    frames = (png((7, 2)), png((4, 5)), png((7, 2), (4, 5)))
    env = Capture(lambda i: frames[i % len(frames)])
    result = clock.wait(env, baseline, until="change", region=[3, 1, 7, 5], timeout_s=1)
    assert result.status == "unchanged"
    assert result.elapsed_s == pytest.approx(1)
    assert result.obs is env.observations[-1]
    assert result.obs.screenshot in frames


def test_region_can_settle_while_rest_of_desktop_keeps_changing(clock):
    stable_target = png((4, 2))
    moving_elsewhere = png((4, 2), (10, 7))
    env = Capture(lambda i: (stable_target, moving_elsewhere)[i % 2])
    result = clock.wait(env, png(), region=[3, 1, 7, 5], timeout_s=2)
    assert result.status == "settled"
    assert 0 < result.elapsed_s < 2
    assert result.obs is env.observations[-1]


@pytest.mark.parametrize("size", [(16, 10), (4, 4)])
@pytest.mark.parametrize("until", ["settled", "change"])
def test_resize_invalidates_region_even_if_still_inside_new_geometry(clock, size, until):
    new_frame = png(size=size)
    env = Capture([new_frame].__getitem__)
    result = clock.wait(env, png(), region=[4, 1, 8, 7], until=until, timeout_s=1)
    assert result.status == "geometry_changed"
    assert (result.obs.width, result.obs.height, result.obs.screenshot) == (*size, new_frame)
    assert clock.value == 0 and len(env.observations) == 1


@pytest.mark.parametrize("region", [
    [], [2, 1, 4], [1, 1, 8, 7, 7], [False, 1, 4, 3], [1.0, 1, 4, 3], ["2", 1, 4, 3],
    [-1, 0, 2, 3], [0, 0, 13, 2], [0, 0, 3, 9], [4, 2, 4, 3], [3, 5, 5, 2],
])
def test_invalid_region_rejected_before_capture(clock, region):
    env = Capture(lambda i: pytest.fail("Invalid region triggered a screen read"))
    with pytest.raises(ValueError):
        clock.wait(env, png(), region=region)


def test_region_requires_a_baseline(clock):
    env = Capture(lambda i: pytest.fail("A region with no reference triggered a screen read"))
    with pytest.raises(ValueError):
        clock.wait(env, None, region=[0, 0, 1, 1])


@pytest.mark.parametrize("cancel_at_capture", [False, True])
def test_cancellation_before_or_during_an_observation_prevents_publication(clock, cancel_at_capture):
    class Aborted(Exception):
        pass

    cancelled = not cancel_at_capture

    def frame(_):
        nonlocal cancelled
        cancelled = True
        return png((3, 2))

    def check():
        if cancelled:
            raise Aborted("cancelled")

    env = Capture(frame)
    with pytest.raises(Aborted):
        clock.wait(env, png(), until="change", timeout_s=1, check_cancel=check)
    assert len(env.observations) == int(cancel_at_capture)
    assert clock.value == 0


def tool_content(reply):
    """MCP 2 returns a result object; 1.x returns blocks or a (blocks, metadata) pair."""
    if isinstance(reply, tuple):
        return reply[0]
    return getattr(reply, "content", reply)


def test_mcp_chained_region_waits_publish_and_record_the_frame_that_woke_the_client(tmp_path, monkeypatch):
    import asyncio
    import base64
    from types import SimpleNamespace

    pytest.importorskip("mcp")
    from legato import mcp_server

    first = png((2, 2), (10, 7))
    first_repacked = png((2, 2), (10, 7), note="these are the same pixels", level=9)
    second = png((2, 2))
    frames = [png(), png((10, 7)), first, first_repacked, second]
    capture = Capture(frames.__getitem__)
    server = mcp_server.build_server(lambda res: (None, capture), image_format="png", record=str(tmp_path))
    clock = Clock()
    monkeypatch.setattr(mcp_server.screen, "time", SimpleNamespace(
        monotonic=clock.monotonic, time=clock.monotonic, sleep=clock.sleep,
    ))

    async def run():
        result = await server.call_tool("desktop_open", {})
        desktop_id = tool_content(result)[0].text.split()[1]
        for index, (region, expected) in enumerate([([2, 2, 3, 3], first), ([10, 7, 11, 8], second)], start=2):
            reply = await server.call_tool("desktop_wait", {
                "desktop_id": desktop_id, "until": "change", "region": region, "timeout_s": 2,
            })
            message, image = tool_content(reply)
            assert "chang" in message.text.lower() and "region" in message.text.lower()
            assert image.type == "image"
            assert base64.b64decode(image.data) == expected
            assert (tmp_path / desktop_id / f"{index:04d}-wait.png").read_bytes() == expected
        await server.call_tool("desktop_close", {"desktop_id": desktop_id})

    asyncio.run(run())
    assert len(capture.observations) == len(frames)


@pytest.mark.parametrize("options", [{"text": "Done", "until": "change"}, {"text": "Done", "region": [1, 1, 3, 2]}])
def test_mcp_refuses_text_with_visual_controls_before_inspecting_desktop(options):
    import asyncio

    pytest.importorskip("mcp")
    from legato.mcp_server import build_server

    capture = Capture([png()].__getitem__)
    reads = []
    capture.read = lambda **kwargs: reads.append(True) or "Done"
    server = build_server(lambda res: (None, capture))

    async def run():
        desktop_id = tool_content(await server.call_tool("desktop_open", {}))[0].text.split()[1]
        with pytest.raises(Exception, match="text"):
            await server.call_tool("desktop_wait", {"desktop_id": desktop_id, **options})
        await server.call_tool("desktop_close", {"desktop_id": desktop_id})

    asyncio.run(run())
    assert not reads and len(capture.observations) == 1


@pytest.mark.parametrize("intervening_tool", ["desktop_screenshot", "desktop_close"])
def test_concurrent_close_or_replacement_prevents_stale_mcp_wait_publication(tmp_path, monkeypatch, intervening_tool):
    import asyncio
    import threading
    from types import SimpleNamespace

    pytest.importorskip("mcp")
    from legato import mcp_server

    baseline = png()
    # A capture backend can hand out the same bytes object for separate, identical observations.
    # If resumed stale work captures once more, it will see a change and incorrectly publish it.
    capture = Capture([baseline, baseline, baseline, png((4, 4))].__getitem__)
    server = mcp_server.build_server(lambda res: (None, capture), record=str(tmp_path))
    waiting, resume = threading.Event(), threading.Event()

    def sleep(_):
        waiting.set()
        assert resume.wait(3), "the concurrent desktop operation did not complete"

    monkeypatch.setattr(mcp_server.screen, "time", SimpleNamespace(monotonic=lambda: 0.0, time=lambda: 0.0, sleep=sleep))

    async def run():
        desktop_id = tool_content(await server.call_tool("desktop_open", {}))[0].text.split()[1]
        arguments = {"desktop_id": desktop_id}
        pending = asyncio.create_task(server.call_tool("desktop_wait", {**arguments, "until": "change"}))
        try:
            assert await asyncio.to_thread(waiting.wait, 3), "the wait did not start polling"
            await server.call_tool(intervening_tool, arguments)
        finally:
            resume.set()
        with pytest.raises(Exception, match="closed|replaced"):
            await pending
        if intervening_tool != "desktop_close":
            await server.call_tool("desktop_close", arguments)
        assert not list((tmp_path / desktop_id).glob("*-wait.png"))

    asyncio.run(run())
    assert len(capture.observations) == (3 if intervening_tool == "desktop_screenshot" else 2)


def test_plain_wait_survives_concurrent_preview_and_returns_fresh_frame(tmp_path, monkeypatch):
    import asyncio
    import base64
    import threading

    pytest.importorskip("mcp")
    from legato import mcp_server
    from legato.desktops.visual_wait import VisualWaitResult

    baseline, latest = png(), png((4, 4))
    capture = Capture([baseline, baseline, latest].__getitem__)
    server = mcp_server.build_server(lambda _: (None, capture), image_format="png", record=str(tmp_path))
    waiting, resume = threading.Event(), threading.Event()

    def wait(env, previous, **kwargs):
        waiting.set()
        assert resume.wait(3)
        kwargs["check_cancel"]()
        return VisualWaitResult(Obs(previous, *png_size(previous)), "settled", 1.0)

    monkeypatch.setattr(mcp_server.screen, "wait_visual", wait)

    async def run():
        opened = tool_content(await server.call_tool("desktop_open", {}))
        args = {"desktop_id": opened[0].text.split()[1]}
        pending = asyncio.create_task(server.call_tool("desktop_wait", args))
        try:
            assert await asyncio.to_thread(waiting.wait, 3)
            await server.call_tool("desktop_screenshot", args)
        finally:
            resume.set()
        result = tool_content(await pending)
        assert base64.b64decode(result[-1].data) == latest
        assert next((tmp_path / args["desktop_id"]).glob("*-wait.png")).read_bytes() == latest
        await server.call_tool("desktop_close", args)

    asyncio.run(run())
    assert len(capture.observations) == 3

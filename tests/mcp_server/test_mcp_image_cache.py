"""A new observation is always captured, even when the previous JPEG can be reused."""
import asyncio
import base64
from io import BytesIO

import pytest
from PIL import Image

pytest.importorskip("mcp")
import legato
from legato.mcp_server import build_server, to_image


def blocks(reply):
    if isinstance(reply, tuple):
        return reply[0]
    return getattr(reply, "content", reply)


def png(color, size=(64, 40)):
    out = BytesIO()
    Image.new("RGB", size, color).save(out, format="PNG")
    return out.getvalue()


def test_image_cache_checks_exact_source_quality_and_desktop(monkeypatch):
    first, second = png("red"), png("blue", (65, 40))
    saves = []
    save = Image.Image.save

    def track(image, *args, **kwargs):
        saves.append(kwargs.get("format"))
        return save(image, *args, **kwargs)

    monkeypatch.setattr(Image.Image, "save", track)
    state = {}
    one = to_image(first, desktop=state)
    two = to_image(bytes(bytearray(first)), desktop=state)
    assert one is not two and one.data == two.data
    assert saves == ["JPEG"]
    to_image(first, desktop={})
    to_image(first, quality=70, desktop=state)
    to_image(first, "png", desktop=state)
    assert len(saves) == 3
    changed = to_image(second, desktop=state)
    assert changed.data != one.data and Image.open(BytesIO(changed.data)).size == (65, 40)
    to_image(first, desktop=state)
    assert len(saves) == 5       # a single entry, evicted when the screen changed


def test_failed_conversion_is_retried(monkeypatch):
    source = png("orange")
    state = {}
    with monkeypatch.context() as mp:
        def fail(*args, **kwargs):
            raise OSError("encoding failed")

        mp.setattr(Image.Image, "save", fail)
        assert to_image(source, desktop=state).data == source
    assert to_image(source, desktop=state).data.startswith(b"\xff\xd8")


def test_mcp_always_captures_and_records_each_screenshot(tmp_path, monkeypatch):
    first, last = png("red"), png("blue", (80, 45))
    captures = iter([first, bytes(bytearray(first)), last])
    saved = []
    save = Image.Image.save

    def track(image, *args, **kwargs):
        saved.append(kwargs.get("format"))
        return save(image, *args, **kwargs)

    monkeypatch.setattr(Image.Image, "save", track)
    env = legato.attach(screenshot=lambda: next(captures), execute=lambda action: None)
    server = build_server(lambda size: (None, env), record=str(tmp_path))

    async def run():
        opened = blocks(await server.call_tool("desktop_open", {}))
        did = opened[0].text.split()[1]
        args = {"desktop_id": did}
        same = blocks(await server.call_tool("desktop_screenshot", args))
        different = blocks(await server.call_tool("desktop_screenshot", args))
        assert opened[1].data == same[0].data
        assert Image.open(BytesIO(base64.b64decode(different[0].data))).size == (80, 45)
        assert [(tmp_path / did / name).read_bytes() for name in
                ("0001-open.png", "0002-screenshot.png", "0003-screenshot.png")] == [first, first, last]
        await server.call_tool("desktop_close", args)

    asyncio.run(run())
    assert next(captures, None) is None
    assert saved == ["JPEG", "JPEG"]

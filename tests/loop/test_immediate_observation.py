"""One dispatch, one fresh capture, and the same input checks on a moving screen."""
import asyncio

import pytest

from legato.actions import Action
from legato.desktops.env import DesktopError, Env
from legato.mac_vm import GuestScreen
from legato.safety import Stopped
from test_mcp import png
from test_visual_wait import tool_content


def test_immediate_calls_custom_observer_and_leaves_default_wait_in_place(monkeypatch):
    events = []

    class Window(Env):
        def observe(self):
            events.append("observe window")
            return super().observe()

    env = Window(png, lambda a: events.append(a.type), fixed_wait_s=0.3)
    monkeypatch.setattr("legato.desktops.env.time.sleep", lambda seconds: events.append(seconds))
    obs = env.act(Action("key", keys="Down"), settle=False)
    assert obs.screenshot == png() and env.last["settle_s"] == 0
    assert events == ["key", "observe window"]
    env.act(Action("key", keys="Down"))
    assert events[2:] == ["key", 0.3, "observe window"]


def test_guarded_guest_checks_console_before_dispatch(monkeypatch):
    def stop():
        raise Stopped("guest console unavailable")

    monkeypatch.setattr("legato.mac_vm.verify_console", stop)
    guest = GuestScreen.__new__(GuestScreen)
    with pytest.raises(Stopped, match="console unavailable"):
        guest.act(Action("click", x=10, y=20), settle=False)


def test_step_provider_declines_before_sending_input():
    def unexpected(*_):
        pytest.fail("provider called")

    env = Env(unexpected, unexpected, step=unexpected)
    with pytest.raises(DesktopError, match="direct input"):
        env.act(Action("click", x=9, y=8), settle=False)


@pytest.mark.parametrize("failure", [True, False])
def test_mcp_immediate_never_replays_input_and_returns_first_frame(failure):
    from legato.mcp_server import build_server

    events = []

    def capture():
        events.append("capture")
        if failure and events.count("capture") > 1:
            raise OSError("display disappeared")
        return png(72, 45)

    env = Env(capture, lambda a: events.append(a.type))
    server = build_server(lambda size: (None, env), image_format="png")

    async def run():
        did = tool_content(await server.call_tool("desktop_open", {}))[0].text.split()[1]
        args = dict(desktop_id=did, action="click", x=2, y=2, observation="immediate")
        try:
            if failure:
                with pytest.raises(Exception, match="Input was sent"):
                    await server.call_tool("desktop_act", args)
            else:
                text, image = tool_content(await server.call_tool("desktop_act", args))
                assert "input sent" in text.text and image.type == "image"
        finally:
            await server.call_tool("desktop_close", {"desktop_id": did})

    asyncio.run(run())
    assert events == ["capture", "click", "capture"]

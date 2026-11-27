"""Opt-in check on a Mac. Leave the permission-granted terminal in front."""
import os
import sys
import time

import pytest

from legato.actions import Action
from test_background_live import center, clipboard, find, front_pid, pointer, site, text_of  # noqa: F401

pytestmark = pytest.mark.skipif(sys.platform != "darwin" or os.getenv("LEGATO_TEST_BACKGROUND") != "1",
                                reason="requires an interactive macOS session")


def test_virtual_displays_route_concurrent_safari_input(site):
    """Two signed-in Safari windows, each on its own display, with Terminal in front."""
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import ExitStack
    import ApplicationServices as AS
    from AppKit import NSWorkspace
    from legato.virtual_display import VirtualDisplayEnv

    before = (front_pid(), pointer(), clipboard())
    initial = NSWorkspace.sharedWorkspace().frontmostApplication()
    assert initial is not None, "The foreground app must be observable before starting"
    personal_app = AS.AXUIElementCreateApplication(initial.processIdentifier())

    def check_front():
        # AXFrontmost is the strict check, but on a busy Mac it transiently returns kAXErrorCannotComplete
        # (-25204); that is "could not read", not "not frontmost". Retry, and fall back to the window-list
        # front (what the runtime itself trusts), which never blocks. A clean read of frontmost=False still fails.
        for _ in range(20):
            err, frontmost = AS.AXUIElementCopyAttributeValue(personal_app, "AXFrontmost", None)
            if err == 0:
                assert frontmost, "The user's original app must be verifiably frontmost"
                return
            time.sleep(0.05)
        assert front_pid() == initial.processIdentifier(), "The user's original app must stay frontmost"

    check_front()
    with ExitStack() as stack:
        desktops = []
        for i in range(2):
            env = VirtualDisplayEnv("Safari")
            stack.callback(env.close)
            check_front()
            env.open_url(site[0] + f"?virtual={i}")
            check_front()
            desktops.append(env)
        assert desktops[0].display.handle.displayID() != desktops[1].display.handle.displayID()

        def fill(env, text):
            field = find(env.m.target, lambda el, role: role == "AXTextField" and
                         any("name" in text_of(el, key).lower() for key in ("AXTitle", "AXDescription")))
            assert field is not None
            env.act(Action("click", *center(env, field)))
            check_front()
            env.act(Action("type", text=text))
            check_front()
            return text_of(field, "AXValue")

        with ThreadPoolExecutor(2) as pool:
            futures = [pool.submit(fill, env, word) for env, word in zip(desktops, ("alpha", "bravo"))]
            assert [f.result() for f in futures] == ["alpha", "bravo"]
    check_front()
    assert (front_pid(), pointer(), clipboard()) == before

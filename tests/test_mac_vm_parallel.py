"""Rehearse the dual-VM coordinator and its causal checks without input devices."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from mac_vm_acceptance import HostTyping
from mac_vm_parallel import Guest, exercise, guest_session


class App:
    def __init__(self, index, fault):
        self.boot_id = f"boot-{index}"
        self.token = f"payload-{index}"
        # PIDs can coincide across real VMs.
        self.apps = {"source": {"x": 10, "y": 10, "pid": 21}, "target": {"x": 60, "y": 50, "pid": 22}}
        self.events = asyncio.Queue()
        self.entered = False
        self.released = False
        self.fault = fault

    async def call(self, name, **args):
        assert name == "desktop_act"
        action = args["action"]
        if action == "drag":
            assert [args[k] for k in ("x", "y", "end_x", "end_y")] == [10, 10, 60, 50]
            self.events.put_nowait(("source", "left_mouse_dragged"))
            self.events.put_nowait(("target", "wrong_payload" if self.fault == "payload" else "received_drop"))
        elif action == "key":
            assert args["keys"] == "super+j"
            self.entered = True
            self.events.put_nowait(("target", "shortcut_entered"))
        else:
            assert action == "click"
        # Simulate MCP completing before the target finishes its native callback.
        return SimpleNamespace(is_error=False, text="")

    async def expect(self, role, event):
        assert await asyncio.wait_for(self.events.get(), .8) == (role, event), "missing native receipt"

    async def release_shortcut(self):
        assert self.entered and not self.released
        self.released = True
        self.events.put_nowait(("target", "exited_early" if self.fault == "receipt" else "command_j_after_drop"))


def simulate(fault=""):
    async def run():
        apps = [App(0, ""), App(1, fault)]
        if fault == "aliases":
            apps[1].boot_id = apps[0].boot_id
        if fault == "nonce":
            apps[1].token = apps[0].token
        field = SimpleNamespace(text="", keys=0)
        def length():
            if fault == "focus" and field.text:
                raise RuntimeError("host field lost focus")
            return len(field.text)
        field.field_length = length
        field.key_downs = lambda: field.keys
        field.has_marker = lambda marker: marker == field.text
        host = HostTyping(field, "1234")
        if fault == "sampling":
            host.max_gap = .7

        def type_marker():
            assert all(app.entered and not app.released for app in apps)
            field.text = "4321" if fault == "text" else host.marker
            field.keys = 6 if fault == "keys" else len(host.marker)

        guests = [Guest(a, f"desk-{i}", a) for i, a in enumerate(apps)]
        return await exercise(guests, host, type_marker)
    return asyncio.run(run())


def test_accepts_simultaneous_callbacks_even_after_mcp_has_returned():
    result = simulate()
    assert result["distinct_guest_boots"] and result["host_hid_key_downs"] == 4
    assert all(g["received_own_drop"] and g["completed_shortcut"] for g in result["guests"])


@pytest.mark.parametrize(("fault", "error"), [
    ("aliases", "independent guest boots"), ("nonce", "unique drag payload"),
    ("payload", "missing native receipt"), ("receipt", "missing native receipt"),
    ("sampling", "stalled"), ("focus", "lost focus"), ("keys", "observed 6"), ("text", "matched=False")
])
def test_rejects_incomplete_evidence(fault, error):
    with pytest.raises((AssertionError, RuntimeError), match=error):
        simulate(fault)


def test_failure_to_open_second_guest_closes_first(monkeypatch):
    from contextlib import AsyncExitStack, asynccontextmanager
    import mac_vm_parallel as parallel

    closed = []
    @asynccontextmanager
    async def connection(*args, **kw):
        yield args[1][-1]
    @asynccontextmanager
    async def fixture(alias, **kw):
        if alias == "b":
            raise RuntimeError("second fixture failed")
        yield SimpleNamespace(ready=AsyncMock())
    async def call(alias, tool, **kw):
        if tool == "desktop_close":
            closed.append((alias, kw["desktop_id"]))
        return SimpleNamespace(structured={"desktop_id": alias, "width": 800, "height": 600})
    monkeypatch.setattr(parallel, "client", connection)
    monkeypatch.setattr(parallel, "fixture", fixture)
    monkeypatch.setattr(parallel, "call", call)
    async def run():
        async with AsyncExitStack() as stack:
            for alias in ("a", "b"):
                await stack.enter_async_context(guest_session(alias))
    with pytest.raises(RuntimeError, match="second fixture failed"):
        asyncio.run(run())
    assert closed == [("b", "b"), ("a", "a")]

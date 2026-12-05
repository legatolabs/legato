import asyncio
from contextlib import asynccontextmanager
import json
from types import SimpleNamespace

import pytest

import mac_vm_acceptance as check


class FakeField:
    def __init__(self, marker, paste=False):
        self.marker = marker
        self.text = ""
        self.paste = paste

    def field_length(self):
        return len(self.text)

    def key_downs(self):
        return int(bool(self.text)) if self.paste else len(self.text)

    def has_marker(self, expected):
        return self.text == expected


class Worker:
    def __init__(self, field, stream, messages, *, overlap=True):
        self.field, self.stream, self.messages = field, stream, messages
        self.overlap = overlap
        self.closed = False

    async def call(self, tool, **args):
        if tool == "desktop_open":
            structured = dict(width=800, height=600, desktop_id="vmtest")
        else:
            assert args["desktop_id"] == "vmtest"
            structured = None
        if tool == "desktop_close":
            self.closed = True
        if tool == "desktop_act":
            action = args["action"]
            if action == "drag":
                assert (args["x"], args["y"], args["end_x"], args["end_y"]) == (200, 300, 600, 300)
                self.emit("source", "left_mouse_dragged")
                self.emit("target", "received_drop")
                if self.overlap:
                    self.field.text = self.field.marker
            elif action == "key":
                assert args["keys"] == "super+j"
                self.emit("target", "command_j_after_drop")
            else:
                assert action == "click"
        return SimpleNamespace(structured=structured, text="", is_error=False)

    def emit(self, role, event, **kwargs):
        message = dict(pid=1 if role == "source" else 2, event=event, role=role, token="token", **kwargs)
        message.update(self.messages.get(event, {}))
        self.stream.feed_data((json.dumps(message) + "\n").encode())


def run(monkeypatch, *, messages=None, overlap=True, paste=False):
    async def test():
        field = FakeField("human", paste)
        stream = asyncio.StreamReader()
        worker = Worker(field, stream, messages or {}, overlap=overlap)
        @asynccontextmanager
        async def fixture(alias):
            assert alias == "private-guest"
            worker.emit("source", "ready", x=200, y=300, width=800, height=600)
            worker.emit("target", "ready", x=600, y=300, width=800, height=600)
            yield check.Witness(stream, "token")
        monkeypatch.setattr(check, "fixture", fixture)
        asyncio.get_running_loop().call_later(.01, setattr, field, "text", field.marker[0] if overlap else field.marker)
        try:
            return await check.exercise(worker, "private-guest", field, field.marker)
        finally:
            assert worker.closed
    return asyncio.run(test())


def test_cross_app_drag_and_shortcut(monkeypatch):
    report = run(monkeypatch)
    assert report["held_drag_received"] and report["command_j_received_after_drop"]
    assert report["host_typing_during_guest_requests"] == ["drag"]
    assert report["host_hid_key_downs"] == 5


@pytest.mark.parametrize(("changed", "error"), [
    ({"received_drop": {"token": "old"}}, "Unexpected guest"),
    ({"received_drop": {"pid": 1}}, "Missing guest target event received_drop"),
    ({"left_mouse_dragged": {"event": "mouse_moved"}}, "Missing guest source"),
    ({"command_j_after_drop": {"event": "plain_j"}}, "Missing guest target"),
    ({"ready": {"width": 400}}, "captured primary screen"),
])
def test_wrong_guest_event_rejected(monkeypatch, changed, error):
    with pytest.raises(RuntimeError, match=error):
        run(monkeypatch, messages=changed)


def test_typing_outside_guest_requests_rejected(monkeypatch):
    with pytest.raises(RuntimeError, match="did not advance"):
        run(monkeypatch, overlap=False)


def test_pasted_host_marker_rejected(monkeypatch):
    with pytest.raises(RuntimeError, match="key-down count"):
        run(monkeypatch, paste=True)


def test_fixture_cleanup_preserves_action_error(monkeypatch, capsys):
    from legato import mac_vm

    async def test():
        class Pipe:
            def write(self, _data):
                pass

            async def drain(self):
                pass

            def close(self):
                pass

        class FailedProc:
            stdin = Pipe()
            stdout = None
            returncode = 1

            async def wait(self):
                return self.returncode

        async def start(*_args, **_kwargs):
            return FailedProc()

        monkeypatch.setattr(mac_vm, "ssh_command", lambda *args: ["ssh"])
        monkeypatch.setattr(asyncio, "create_subprocess_exec", start)
        async with check.fixture("example"):
            raise RuntimeError("missing drag")

    with pytest.raises(RuntimeError, match="missing drag"):
        asyncio.run(test())
    assert "Fixture cleanup also failed" in capsys.readouterr().err


@pytest.mark.parametrize("disconnect", ["eof", "termination"])
def test_supervisor_reaps_both_fixture_processes(tmp_path, disconnect):
    import os
    import subprocess
    import sys
    import time
    from pathlib import Path

    if os.name != "posix":
        pytest.skip("The guest supervisor uses POSIX process and pipe semantics")
    child_script = tmp_path / "dummy_app.py"
    child_script.write_text(
        "import os, pathlib, sys, time\n"
        "pathlib.Path(__file__).with_suffix('.' + sys.argv[2]).write_text(str(os.getpid()))\n"
        "time.sleep(120)\n"
    )
    supervisor = subprocess.Popen(
        [sys.executable, "-c", "import sys, mac_vm_acceptance_apps as app; "
         "app.__file__ = sys.argv[1]; app.supervise('challenge')", str(child_script)],
        cwd=Path(check.__file__).parent, stdin=subprocess.PIPE)
    try:
        receipts = [child_script.with_suffix("." + name) for name in ("source", "target")]
        deadline = time.monotonic() + 8
        while not all(r.exists() and r.stat().st_size for r in receipts):
            assert supervisor.poll() is None and time.monotonic() < deadline
            time.sleep(.02)
        if disconnect == "eof":
            supervisor.stdin.close()
            assert supervisor.wait(timeout=8) == 0
        else:
            supervisor.terminate()
            assert supervisor.wait(timeout=8) != 0
        for receipt in receipts:
            with pytest.raises(ProcessLookupError):
                os.kill(int(receipt.read_text()), 0)
    finally:
        supervisor.stdin.close()
        if supervisor.poll() is None:
            supervisor.terminate()
            supervisor.wait(timeout=8)

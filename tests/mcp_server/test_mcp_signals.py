"""`legato mcp` closes its open desktops when it is told to stop (SIGTERM, SIGHUP), not only when its stdin closes."""
import asyncio
import os
import signal
import sys
import time
from pathlib import Path

import pytest

import legato

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")

DESKTOP = """
import os, pathlib, legato
OUT = pathlib.Path({out!r})
class Box:
    def kill(self):
        (OUT / "closed").write_text("yes")
def desktop(width, height):
    (OUT / "pid").write_text(str(os.getpid()))
    return Box(), legato.attach(screenshot=lambda: {png!r}, execute=lambda a: None, fixed_wait_s=0.0)
"""


def _png() -> bytes:
    import io
    from PIL import Image
    b = io.BytesIO()
    Image.new("RGB", (8, 8)).save(b, "PNG")
    return b.getvalue()


def _open_then_signal(tmp_path: Path, sig: int) -> Path:
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    (tmp_path / "my_desktop.py").write_text(DESKTOP.format(out=str(tmp_path), png=_png()))
    project = str(Path(legato.__file__).parent.parent)
    params = StdioServerParameters(command=sys.executable, cwd=project,
                                   args=["-m", "legato", "mcp", "--sandbox", f"{tmp_path / 'my_desktop.py'}:desktop"],
                                   env={**os.environ, "PYTHONPATH": project, "LEGATO_CONFIG": str(tmp_path / "s.json")})

    async def run():
        async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as session:
            await session.initialize()
            opened = await session.call_tool("desktop_open", {})
            assert not opened.is_error, opened.content[0].text
            os.kill(int((tmp_path / "pid").read_text()), sig)
            for _ in range(100):
                if (tmp_path / "closed").exists():
                    break
                await asyncio.sleep(0.05)
            assert (tmp_path / "closed").exists(), "the desktop was not closed while the client kept stdin open"
    asyncio.run(asyncio.wait_for(run(), 30))
    return tmp_path / "closed"


def test_sigterm_closes_the_open_desktop(tmp_path):
    """An MCP client that stops a server sends SIGTERM; a Docker desktop left open then ran until removed by hand."""
    assert _open_then_signal(tmp_path, signal.SIGTERM).read_text() == "yes"


def test_sighup_closes_the_open_desktop(tmp_path):
    """Closing the terminal that runs `legato mcp` sends SIGHUP."""
    assert _open_then_signal(tmp_path, signal.SIGHUP).read_text() == "yes"


def _handlers(monkeypatch, close):
    import threading
    from legato import mcp_server

    installed, exits, exited = {}, [], threading.Event()
    monkeypatch.setattr(signal, "signal", lambda sig, handler: installed.setdefault(sig, handler))
    monkeypatch.setattr(os, "_exit", lambda code: (exits.append(code), exited.set()))
    mcp_server.cli._exit_on_hangup(close)
    assert set(installed) == {signal.SIGTERM, signal.SIGHUP}
    return installed, exits, exited


def test_the_handlers_close_the_desktops_then_exit_with_the_signals_status(monkeypatch):
    closed = []
    installed, exits, exited = _handlers(monkeypatch, lambda: closed.append(True))
    installed[signal.SIGTERM](signal.SIGTERM, None)
    assert exited.wait(5) and closed == [True] and exits == [128 + signal.SIGTERM]


def test_the_handlers_exit_even_when_closing_fails(monkeypatch):
    def close():
        raise RuntimeError("docker is gone")
    monkeypatch.setattr("threading.excepthook", lambda args: None)
    installed, exits, exited = _handlers(monkeypatch, close)
    installed[signal.SIGHUP](signal.SIGHUP, None)
    assert exited.wait(5) and exits == [128 + signal.SIGHUP]


def test_a_signal_during_a_screenshot_does_not_deadlock_on_the_frame_lock(monkeypatch):
    """SDK 1 runs tools on the main thread, so the signal can arrive while it holds a desktop's frame lock, which
    closing that desktop takes too."""
    import threading
    frame_lock, closed = threading.Lock(), []

    def close():
        with frame_lock:
            closed.append(True)
    installed, exits, exited = _handlers(monkeypatch, close)
    with frame_lock:                              # the interrupted capture
        installed[signal.SIGTERM](signal.SIGTERM, None)   # returns, so the capture can go on and release it
        assert not exited.is_set()
    assert exited.wait(5) and closed == [True] and exits == [128 + signal.SIGTERM]


def test_a_second_signal_while_closing_closes_once(monkeypatch):
    import threading
    release, calls = threading.Event(), []

    def close():
        calls.append(True)
        release.wait(5)
    installed, exits, exited = _handlers(monkeypatch, close)
    installed[signal.SIGTERM](signal.SIGTERM, None)
    installed[signal.SIGHUP](signal.SIGHUP, None)
    release.set()
    assert exited.wait(5) and calls == [True] and exits == [128 + signal.SIGTERM]


def test_closing_releases_a_desktop_that_is_still_opening():
    """A signal during desktop_open: its desktop is started but not open yet, and exiting skips its own cleanup."""
    import threading
    from legato.mcp_server import build_server

    first_shot, go_on, killed = threading.Event(), threading.Event(), []

    class Box:
        def kill(self):
            killed.append(True)

    def screenshot():
        first_shot.set()
        go_on.wait(5)
        return _png()
    srv = build_server(lambda res: (Box(), legato.attach(screenshot=screenshot, execute=lambda a: None,
                                                          fixed_wait_s=0.0)))
    opening = threading.Thread(target=lambda: asyncio.run(srv.call_tool("desktop_open", {})), daemon=True)
    opening.start()
    assert first_shot.wait(5)
    srv.close_left()
    assert killed == [True]
    go_on.set()
    opening.join(5)


def test_a_second_close_waits_for_the_first_to_finish():
    """atexit's close after a signal's: it finds the desktops already taken, and returning early would let the process
    exit while the first is still closing them."""
    import threading
    from legato.mcp_server import build_server

    closing, closed = threading.Event(), []

    class Box:
        def kill(self):
            closing.set()
            time.sleep(0.5)
            closed.append(True)

    srv = build_server(lambda res: (Box(), legato.attach(screenshot=_png, execute=lambda a: None, fixed_wait_s=0.0)))
    asyncio.run(srv.call_tool("desktop_open", {}))
    first = threading.Thread(target=srv.close_left, daemon=True)
    first.start()
    assert closing.wait(5)
    srv.close_left()
    assert closed == [True]
    first.join(5)

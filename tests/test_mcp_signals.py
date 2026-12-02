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
    asyncio.run(asyncio.wait_for(run(), 30))
    return tmp_path / "closed"


def test_sigterm_closes_the_open_desktop(tmp_path):
    """An MCP client that stops a server sends SIGTERM; a Docker desktop left open then ran until removed by hand."""
    assert _open_then_signal(tmp_path, signal.SIGTERM).read_text() == "yes"


def test_sighup_closes_the_open_desktop(tmp_path):
    """Closing the terminal that runs `legato mcp` sends SIGHUP."""
    assert _open_then_signal(tmp_path, signal.SIGHUP).read_text() == "yes"


def test_the_handlers_exit_with_the_signals_status(monkeypatch):
    from legato import mcp_server

    installed = {}
    monkeypatch.setattr(signal, "signal", lambda sig, handler: installed.setdefault(sig, handler))
    mcp_server._exit_on_hangup()
    assert set(installed) == {signal.SIGTERM, signal.SIGHUP}
    with pytest.raises(SystemExit) as e:
        installed[signal.SIGTERM](signal.SIGTERM, None)
    assert e.value.code == 128 + signal.SIGTERM

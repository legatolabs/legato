"""Real stdio transports with a fake server. These tests never open a desktop."""
import asyncio
from importlib.metadata import version
import os
from pathlib import Path
import sys

import pytest
from packaging.version import Version

pytest.importorskip("mcp")
if Version(version("mcp")).release[:2] < (1, 19):
    pytest.skip("the overlap rehearsal uses the MCP 1.19+ client API", allow_module_level=True)

from seat_overlap_client import client


def run_server():
    try:
        from mcp.server.mcpserver import MCPServer
    except ImportError:
        from mcp.server.fastmcp import FastMCP as MCPServer

    server = MCPServer("fake", instructions="test transport")

    @server.tool()
    def identify() -> dict[str, int]:
        return {"pid": os.getpid()}

    @server.tool()
    def fail() -> str:
        raise ValueError("injected failure")

    @server.tool()
    async def block(started: str) -> str:
        Path(started).touch()
        await asyncio.Event().wait()
        return "completed"

    server.run()


def fake_client(*, timeout=10):
    # Propagate an isolated MCP SDK installation when running the compatibility matrix.
    return client(sys.executable, [str(Path(__file__).resolve())],
                  env={"PYTHONPATH": os.pathsep.join(sys.path)}, timeout=timeout)


def assert_reaped(pid):
    if os.name == "posix":
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


def test_independent_sessions_out_of_order_disconnect():
    async def check():
        async with fake_client() as a, fake_client() as b, fake_client() as c:
            assert a.instructions == "test transport"
            assert await a.tool_names() == {"identify", "block", "fail"}
            replies = await asyncio.gather(*(worker.call("identify") for worker in (a, b, c)))
            assert all(not r.is_error and r.text for r in replies)
            pids = [r.structured["pid"] for r in replies]
            assert len(set(pids)) == 3

            await a.disconnect()
            assert_reaped(pids[0])
            error = await b.call("fail")
            assert error.is_error and "fail" in error.text.lower()
            assert (await c.call("identify")).structured["pid"] == pids[2]
            await a.disconnect()
            with pytest.raises(ConnectionError):
                await a.call("identify")
        for pid in pids:
            assert_reaped(pid)
    asyncio.run(check())


def test_disconnect_with_a_request_in_flight(tmp_path):
    async def check():
        async with fake_client() as worker:
            pid = (await worker.call("identify")).structured["pid"]
            marker = tmp_path / "started"
            request = asyncio.create_task(worker.call("block", started=str(marker)))
            try:
                async def wait_started():
                    while not marker.exists():
                        await asyncio.sleep(0.01)
                await asyncio.wait_for(wait_started(), 3)
                await asyncio.wait_for(worker.disconnect(), 8)
                with pytest.raises(Exception):
                    await asyncio.wait_for(asyncio.shield(request), 1)
                assert request.done(), "the caller hung after disconnect"
                assert_reaped(pid)
            finally:
                if not request.done():
                    request.cancel()
                    await asyncio.gather(request, return_exceptions=True)
    asyncio.run(check())


@pytest.mark.skipif(os.name != "posix", reason="checks POSIX kill and reap after ignored stdin/TERM")
def test_unresponsive_initialization_kills_and_reaps(tmp_path):
    marker = tmp_path / "pid"
    script = """import os, signal, sys, time
from pathlib import Path
signal.signal(signal.SIGTERM, signal.SIG_IGN)
Path(sys.argv[1]).write_text(str(os.getpid()))
time.sleep(60)
"""
    async def check():
        with pytest.raises(TimeoutError, match="initialization timed out"):
            async with client(sys.executable, ["-c", script, str(marker)], timeout=1):
                pytest.fail("server never responded to initialize")
        assert_reaped(int(marker.read_text()))
    asyncio.run(asyncio.wait_for(check(), 12))


if __name__ == "__main__":
    run_server()

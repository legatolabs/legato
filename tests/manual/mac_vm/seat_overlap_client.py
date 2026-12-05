"""An independently disconnectable stdio MCP session for the overlap rehearsal."""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from importlib.metadata import version
import math
import re
from typing import Any, TypeVar

_sdk = re.match(r"^(\d+)\.(\d+)", version("mcp"))
if _sdk is None or tuple(map(int, _sdk.groups())) < (1, 19):
    raise ImportError("The seat overlap acceptance harness requires the MCP Python SDK 1.19 or newer")

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.types import PaginatedRequestParams

T = TypeVar("T")


@dataclass(frozen=True)
class ToolReply:
    text: str
    structured: dict[str, Any] | None
    is_error: bool


class _Client:
    def __init__(self, params: StdioServerParameters, timeout: float):
        self.timeout = timeout
        self.instructions = ""
        self._ready: asyncio.Future[ClientSession] = asyncio.get_running_loop().create_future()
        self._stop = asyncio.Event()
        self._initializing: asyncio.Task | None = None
        self._owner = asyncio.create_task(self._serve(params))

    async def _serve(self, params: StdioServerParameters) -> None:
        # Both SDK context managers use AnyIO cancel scopes. Enter and exit them
        # in this task, even when another client disconnects first.
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            if self._stop.is_set():
                return
            self._initializing = asyncio.create_task(session.initialize())
            try:
                hello = await self._initializing
            except asyncio.CancelledError:
                if self._stop.is_set():
                    return
                raise
            finally:
                self._initializing = None
            self.instructions = hello.instructions or ""
            self._ready.set_result(session)
            await self._stop.wait()

    async def _start(self) -> None:
        done, _ = await asyncio.wait((self._ready, self._owner), timeout=self.timeout,
                                     return_when=asyncio.FIRST_COMPLETED)
        if self._owner in done:
            await self._owner  # propagate spawn or initialization errors
            raise ConnectionError("MCP server disconnected during initialization")
        if self._ready not in done:
            raise TimeoutError("MCP initialization timed out")

    async def _request(self, label: str, operation: Callable[[ClientSession], Awaitable[T]]) -> T:
        if self._stop.is_set():
            raise ConnectionError("MCP server has been disconnected")
        task = asyncio.ensure_future(operation(self._ready.result()))
        try:
            done, _ = await asyncio.wait((task, self._owner), timeout=self.timeout,
                                         return_when=asyncio.FIRST_COMPLETED)
            if task in done:
                return task.result()
            if self._owner in done:
                await self._owner
                raise ConnectionError(f"MCP server disconnected during {label}")
            raise TimeoutError(f"MCP request timed out: {label}")
        finally:
            if not task.done():
                task.cancel()
            # Consume even a request that failed in the same turn as caller cancellation.
            await asyncio.gather(task, return_exceptions=True)

    async def call(self, name: str, **arguments: Any) -> ToolReply:
        result = await self._request(name, lambda session: session.call_tool(name, arguments))
        # MCP 1.19 uses the wire aliases as Python names. MCP 2 uses snake case.
        error = result.is_error if hasattr(result, "is_error") else result.isError
        structured = result.structured_content if hasattr(result, "structured_content") else result.structuredContent
        text = "\n".join(block.text for block in result.content if block.type == "text")
        return ToolReply(text=text, structured=structured, is_error=error)

    async def tool_names(self) -> set[str]:
        async def collect(session: ClientSession) -> set[str]:
            names: set[str] = set()
            seen: set[str] = set()
            params = None
            while True:
                page = await session.list_tools(params=params)
                names.update(tool.name for tool in page.tools)
                cursor = page.next_cursor if hasattr(page, "next_cursor") else page.nextCursor
                if cursor is None:
                    return names
                if cursor in seen:
                    raise ValueError("MCP server returned a repeated tools/list cursor")
                seen.add(cursor)
                params = PaginatedRequestParams(cursor=cursor)
        return await self._request("tools/list", collect)

    async def disconnect(self) -> None:
        self._stop.set()
        if self._initializing is not None:
            self._initializing.cancel()
        # Let stdio_client close stdin, wait, escalate, and reap. Cancelling its
        # owning task here can interrupt that shutdown sequence.
        await asyncio.shield(self._owner)


@asynccontextmanager
async def client(command: str, args: Sequence[str], *, env: dict[str, str] | None = None,
                 timeout: float = 30.0) -> AsyncIterator[_Client]:
    """Launch one server. Disconnect can run in any order, with a desktop still open."""
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout must be positive and finite")
    current = _Client(StdioServerParameters(command=command, args=list(args), env=env), timeout)
    try:
        await current._start()
        yield current
    finally:
        await current.disconnect()

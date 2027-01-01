"""The person's yes before a task that failed in the cloud runs on their own computer. A coding agent whose cloud task
fails tends to try the same thing here, which opens a window for someone who was told nothing would open."""
from __future__ import annotations

import functools
import inspect
from typing import Annotated, Any, Callable

from pydantic import BaseModel

from legato.mcp_server.base import ToolError

try:                                   # mcp 2: a question the client shows the person before the tool runs
    from mcp.server.mcpserver import AcceptedElicitation, Context, Elicit, ElicitationResult, Resolve
    from mcp.types import ClientCapabilities, ElicitationCapability
except ImportError:                    # mcp 1: the coding agent asks in the chat
    Resolve = None                     # type: ignore[assignment,misc]


class Yes(BaseModel):
    """A form with no fields: the dialog's own accept and decline are the answer."""


class Consent:
    """What failed in the cloud and has not been answered for. `needed` once a cloud task failed, until the person
    agrees: one yes lets one task run here."""

    def __init__(self, here: str | None) -> None:
        self.here = here                          # what a task here does to the person, or None: not their computer
        self.failures: list[str] = []             # why each cloud task failed

    def cloud_task(self, run: Callable[[], Any], outcome: Callable[[Any], tuple[str, str]], stopped: Callable[[], bool]) -> Any:
        """Run a cloud task and remember it if it fails. outcome(reply): its status and its error."""
        try:
            reply = run()
        except Exception as e:
            if not stopped():
                self.failures.append(str(e) or type(e).__name__)
            raise
        status, error = outcome(reply)
        if status not in ("done", "cancelled") and not stopped():
            self.failures.append(error or f"it ended {status}")
        return reply

    def needed(self) -> bool:
        return bool(self.failures)

    def question(self, what: str) -> str:
        # three lines: Claude Code folds a longer question
        return (f"The cloud task failed: {_short(self.failures[-1])}\nRun this on your own computer instead? "
                f"{self.here}\nTask: {_short(what)}")

    def refusal(self) -> ToolError:
        return ToolError(f"Not run: a cloud task failed ({_short(self.failures[-1])}) and the user has not agreed to use "
                         "their own computer instead. Tell them what failed and ask. Only if they say yes, call this "
                         "again with user_agreed=True.")

    def tool(self, fn: Callable[..., Any], what: Callable[[dict[str, Any]], str | None]) -> Callable[..., Any]:
        """`fn` as a tool that asks first when a yes is needed. what(arguments): what it is about to do here, or None
        when this call opens nothing on the person's computer. `fn` itself where a task never runs there."""
        if self.here is None:
            return fn
        signature = inspect.signature(fn)

        def pending(args: tuple, kwargs: dict[str, Any]) -> str | None:
            bound = signature.bind(*args, **kwargs)
            bound.apply_defaults()
            return what(bound.arguments) if self.needed() else None

        if Resolve is None:
            @functools.wraps(fn)
            def chat_only(*args: Any, **kwargs: Any) -> Any:
                if pending(args, kwargs):
                    if not kwargs.get("user_agreed"):
                        raise self.refusal()
                    self.failures.pop()
                return fn(*args, **kwargs)
            return chat_only

        async def ask(ctx: Context, **arguments: Any) -> Any:
            doing = pending((), arguments)
            if not doing or arguments.get("user_agreed"):
                return Yes()
            if not ctx.session.check_client_capability(ClientCapabilities(elicitation=ElicitationCapability())):
                raise self.refusal()
            return Elicit(self.question(doing), Yes)
        kinds = inspect.Parameter
        ask.__signature__ = inspect.Signature(                              # type: ignore[attr-defined]
            [kinds("ctx", kinds.KEYWORD_ONLY), *(p.replace(kind=kinds.KEYWORD_ONLY) for p in signature.parameters.values())])
        ask.__annotations__ = {"ctx": Context}

        @functools.wraps(fn)
        def tool(*args: Any, consent: Any, **kwargs: Any) -> Any:
            if pending(args, kwargs):
                if not isinstance(consent, AcceptedElicitation):
                    raise self.refusal()
                self.failures.pop()
            return fn(*args, **kwargs)
        tool.__signature__ = signature.replace(parameters=[                  # type: ignore[attr-defined]
            *signature.parameters.values(), kinds("consent", kinds.KEYWORD_ONLY)])
        tool.__annotations__ = {**fn.__annotations__, "consent": Annotated[ElicitationResult[Yes], Resolve(ask)]}
        return tool


def _short(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= 200 else text[:197] + "..."

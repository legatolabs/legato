"""Tasks that run while the client keeps working: desktop_run_task(wait=False) starts one on a thread of this
server, and desktop_task, desktop_tasks and desktop_task_stop look at and stop them. They live as long as the server:
when it exits, the desktops they opened are closed with the rest."""
from __future__ import annotations

import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

from legato.mcp_server.base import NEW_MCP, TaskSummary, ToolError

RUNNING = "running"


def status_of(reply: Any) -> str:
    """The status of a desktop_run_task reply: its structured status (mcp 2), or its first line (mcp 1)."""
    if NEW_MCP:
        out = getattr(reply, "structured_content", None) or getattr(reply, "structuredContent", None) or {}
        return str(out.get("status") or "error")
    first = str(reply[0]).split("\n", 1)[0] if reply else ""
    return first.removeprefix("status: ") if first.startswith("status: ") else "error"


@dataclass
class Task:
    """One task: what it was asked, when it started, its cancel event, the desktop it runs on once that is open, and
    at the end its status and desktop_run_task's reply."""
    id: str
    task: str
    started: float = field(default_factory=time.monotonic)
    cancel: threading.Event = field(default_factory=threading.Event)
    desktop_id: str | None = None
    status: str = RUNNING
    reply: Any = None
    error: str | None = None
    ended: float | None = None

    @property
    def seconds(self) -> float:
        return round((self.ended or time.monotonic()) - self.started, 2)

    def summary(self) -> TaskSummary:
        return {"task_id": self.id, "task": self.task if len(self.task) <= 200 else self.task[:197] + "...",
                "status": self.status, "seconds": self.seconds, "desktop_id": self.desktop_id, "error": self.error}


class Tasks:
    """This server's tasks, by id, in the order they started."""

    def __init__(self) -> None:
        self.items: dict[str, Task] = {}
        self.lock = threading.Lock()

    def start(self, task: str, run: Callable[[Task], Any], on_error: Callable[[Task, BaseException], Any],
              cancel: threading.Event | None = None, desktop_id: str | None = None) -> Task:
        """Start `run(t)` on a thread and return its Task at once. What `run` returns is the task's reply; if it
        raises, `on_error(t, e)`'s return is. cancel: the event the run watches, which stop() sets. desktop_id: the
        desktop it runs on, when it is given one."""
        t = Task(uuid.uuid4().hex[:12], task, cancel=cancel or threading.Event(), desktop_id=desktop_id)

        def go() -> None:
            try:
                reply = run(t)
            except BaseException as e:  # noqa: BLE001 - a task's failure is its result, not the server's
                if not isinstance(e, (ToolError, RuntimeError, OSError)):
                    logging.getLogger(__name__).exception("task %s failed", t.id)
                t.error = str(e) or type(e).__name__
                reply = on_error(t, e)
            status = status_of(reply)
            with self.lock:
                t.reply, t.status, t.ended = reply, status, time.monotonic()
        with self.lock:
            self.items[t.id] = t
        threading.Thread(target=go, name=f"legato-task-{t.id}", daemon=True).start()
        return t

    def get(self, task_id: str) -> Task:
        t = self.items.get(task_id)
        if t is None:
            raise ToolError(f"no task {task_id!r}; desktop_tasks lists this server's tasks")
        return t

    def running(self) -> list[Task]:
        with self.lock:
            return [t for t in self.items.values() if t.status == RUNNING]

    def all(self) -> list[Task]:
        with self.lock:
            return list(self.items.values())

    def stop(self, task_id: str) -> Task:
        """Ask a task to end: it does before its next model call, with status cancelled."""
        t = self.get(task_id)
        t.cancel.set()
        return t

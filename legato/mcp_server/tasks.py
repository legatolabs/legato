"""Tasks that run while the client keeps working: desktop_run_task(wait=False) starts one on a thread of this
server, and desktop_task, desktop_tasks and desktop_task_stop look at and stop them. They live as long as the server:
when it exits, the desktops they opened are closed with the rest. On a Mac, a task that ends says so in a
notification, for the person who is working in another app."""
from __future__ import annotations

import base64
import logging
import re
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from legato.mcp_server import handoffs, proof
from legato.mcp_server.base import NEW_MCP, TaskSummary, ToolError

RUNNING = "running"


def status_of(reply: Any) -> str:
    """The status of a desktop_run_task reply: its structured status (mcp 2), or its first line (mcp 1)."""
    if NEW_MCP:
        out = getattr(reply, "structured_content", None) or getattr(reply, "structuredContent", None) or {}
        return str(out.get("status") or "error")
    first = str(reply[0]).split("\n", 1)[0] if reply else ""
    return first.removeprefix("status: ") if first.startswith("status: ") else "error"


def outcome(reply: Any) -> tuple[str, str]:
    """The answer and the error of a desktop_run_task reply, "" where it has none (mcp 1: the answer only)."""
    if NEW_MCP:
        out = getattr(reply, "structured_content", None) or getattr(reply, "structuredContent", None) or {}
        return str(out.get("answer") or ""), str(out.get("error") or "")
    lines = str(reply[0]).split("\n") if reply else []
    return next((line.removeprefix("answer: ") for line in lines if line.startswith("answer: ")), ""), ""


def _page_and_screen(reply: Any) -> tuple[str, bytes | None]:
    """The page and the last screen of a desktop_run_task reply, where it has them (mcp 1: the screen only)."""
    if not NEW_MCP:
        return "", reply[1].data if len(reply) > 1 else None
    out = getattr(reply, "structured_content", None) or getattr(reply, "structuredContent", None) or {}
    return str(out.get("page") or ""), next((base64.b64decode(c.data) for c in reply.content if c.type == "image"), None)


def banner(title: str, text: str) -> None:
    """A macOS notification. Nothing on another OS, or when it can't be shown: the task's result does not depend on
    it. The words go to the script as arguments, never into it."""
    if sys.platform != "darwin":
        return
    script = "on run argv\ndisplay notification (item 2 of argv) with title (item 1 of argv)\nend run"
    try:
        subprocess.run(["osascript", "-e", script, title, text], capture_output=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        pass


def _first_line(text: str) -> str:
    return (text.strip().splitlines() or [""])[0][:120]


def statement(text: str) -> str:
    """The first sentence of `text`, at most 110 characters. One of under 20 characters takes the next with it, so that
    "Dr. Lee" and "Done. It costs 5." are not cut at their first full stop. Nor is "Apple Inc. is": a small letter
    follows."""
    line = (text.strip().splitlines() or [""])[0]
    first = re.match(r".{19,}?[.!?](?=\s+[^\sa-z]|\s*$)", line)
    line = first.group() if first else line
    return line if len(line) <= 110 else line[:109].rsplit(" ", 1)[0] + "…"


# A run that hit a limit, in words for the person: its own error names the setting ("max_steps (1) ran out ...").
_LIMITS = {"max_steps": "It ran out of steps", "timeout": "It ran out of time",
           "max_requests": "It used up its model calls"}


def _tell(t: "Task") -> None:
    """The notification for a task that ended: done or not finished, with the first sentence of what it said, or why it
    failed. The Mac app shows a cloud task's, when it is there to. None for a stopped task, whoever stopped it knows, or
    for one the server's exit cut short, which can end in an error when its desktop closes under it."""
    if t.status == "cancelled" or t.cancel.is_set():
        return
    answer, error = outcome(t.reply)
    error = error or t.error or ""
    title = "Done" if t.status == "done" else "Not finished"
    if t.status == "done":
        said = answer or f"It gave no details: {t.task.strip()}"
    elif t.status in _LIMITS:
        said = f"{_LIMITS[t.status]}: {t.task.strip()}"
    elif answer and error in ("", answer):       # the model's own reason
        said = answer
    else:
        said = error or "Your coding agent has the details"
    if t.cloud and _app_tells(t, title, said, answer, error):
        return
    # the whole line of an error: its fix often comes after its first sentence, and a banner has no more to open
    banner(f"Legato: {title}", _first_line(said) if said == error != answer else statement(said))


def _app_tells(t: "Task", title: str, said: str, answer: str, error: str) -> bool:
    """Leave a record of the task for the Mac app. True when the app took it, and so tells the person."""
    if not handoffs.FOLDER.is_dir():
        return False
    try:
        page, screen = _page_and_screen(t.reply)
        record = {"v": 1, "id": t.id, "task": t.task, "status": t.status, "title": title, "statement": statement(said),
                  "answer": answer, "error": error, "page": page, "caption": proof.LAST if screen else "", "doubt": "",
                  "ended": time.time()}
        folder = handoffs.write(record, screen)
        if folder is None:
            return False
        # reading the screenshots takes seconds: the person is told meanwhile, and a session that closes loses only that
        threading.Thread(target=_better_picture, args=(folder, record, list(t.shots), screen), daemon=True,
                         name=f"legato-task-{t.id}-picture").start()
        time.sleep(handoffs.WAIT_S)
        return not handoffs.claim(folder)
    except Exception as e:  # noqa: BLE001 - whatever went wrong, the person is still told
        logging.getLogger(__name__).warning("no record of task %s for the Mac app: %s", t.id, e)
        return False


def _better_picture(folder: Path, record: dict[str, Any], shots: list[bytes], screen: bytes | None) -> None:
    """Put the screenshot that shows the answer in the record, in place of the last screen, and what none of them shows."""
    try:
        picture, caption, doubt = proof.pick(shots, screen, record["answer"], record["task"])
        if picture is not screen or caption != record["caption"] or doubt:
            handoffs.update(folder, {**record, "caption": caption, "doubt": doubt}, picture)
    except Exception as e:  # noqa: BLE001 - the record is whole without it
        logging.getLogger(__name__).warning("no better picture for task %s: %s", record["id"], e)


@dataclass
class Task:
    """One task: what it was asked, when it started, its cancel event, the desktop it runs on once that is open, and
    at the end its status and desktop_run_task's reply, with `done` set once they are stored. cloud: it runs on a
    cloud desktop, so its result may be saved for the Mac app to show. shots: its newest screenshots, for that, until
    the person is told."""
    id: str
    task: str
    started: float = field(default_factory=time.monotonic)
    cancel: threading.Event = field(default_factory=threading.Event)
    desktop_id: str | None = None
    cloud: bool = False
    shots: deque[bytes] = field(default_factory=lambda: deque(maxlen=proof.KEEP))
    status: str = RUNNING
    reply: Any = None
    error: str | None = None
    ended: float | None = None
    done: threading.Event = field(default_factory=threading.Event)

    @property
    def seconds(self) -> float:
        return round((self.ended or time.monotonic()) - self.started, 2)

    def summary(self) -> TaskSummary:
        return {"task_id": self.id, "task": self.task if len(self.task) <= 200 else self.task[:197] + "...",
                "status": self.status, "seconds": self.seconds, "desktop_id": self.desktop_id, "error": self.error}


MAX_RUNNING = 5                           # tasks running at once, by default (legato mcp --max-tasks)


class Tasks:
    """This server's tasks, by id, in the order they started; at most `limit` running at once."""

    def __init__(self, limit: int | None = MAX_RUNNING) -> None:
        self.items: dict[str, Task] = {}
        self.lock = threading.Lock()
        self.limit = limit

    def start(self, task: str, run: Callable[[Task], Any], on_error: Callable[[Task, BaseException], Any],
              cancel: threading.Event | None = None, desktop_id: str | None = None, cloud: bool = False) -> Task:
        """Start `run(t)` on a thread and return its Task at once. What `run` returns is the task's reply; if it
        raises, `on_error(t, e)`'s return is. cancel: the event the run watches, which stop() sets. desktop_id: the
        desktop it runs on, when it is given one. cloud: it runs on a cloud desktop."""
        t = Task(uuid.uuid4().hex[:12], task, cancel=cancel or threading.Event(), desktop_id=desktop_id, cloud=cloud)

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
            t.done.set()
            _tell(t)
            t.shots.clear()
        with self.lock:
            running = [x.id for x in self.items.values() if x.status == RUNNING]
            if self.limit is not None and len(running) >= self.limit:
                raise ToolError(f"{len(running)} tasks are running ({', '.join(running)}), the most this server runs "
                                "at once (legato mcp --max-tasks): wait for one with desktop_task, or stop one with "
                                "desktop_task_stop")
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

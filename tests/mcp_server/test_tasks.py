"""legato.mcp_server.tasks: tasks on threads of the server, their states, stopping one, and a failure as a result."""
from __future__ import annotations

import threading

import pytest

pytest.importorskip("mcp")
from legato.mcp_server.base import NEW_MCP, ToolError, run_result  # noqa: E402
from legato.mcp_server.tasks import RUNNING, Tasks, status_of  # noqa: E402


def reply(status: str):
    return run_result(f"status: {status}\n", None, {"status": status})


def finished(t, timeout=5.0):
    for _ in range(int(timeout / 0.01)):
        if t.status != RUNNING:
            return t
        threading.Event().wait(0.01)
    raise AssertionError(f"task {t.id} still running")


def test_a_task_runs_on_a_thread_and_keeps_its_reply():
    tasks, go = Tasks(), threading.Event()

    def run(t):
        t.desktop_id = "d1"
        go.wait(5)
        return reply("done")
    t = tasks.start("look it up", run, lambda t, e: pytest.fail(str(e)))
    assert t.status == RUNNING and tasks.running() == [t] and tasks.get(t.id) is t
    go.set()
    finished(t)
    assert (t.status, t.desktop_id, status_of(t.reply)) == ("done", "d1", "done")
    assert tasks.running() == [] and tasks.all() == [t]
    s = t.summary()
    assert s["task_id"] == t.id and s["status"] == "done" and s["seconds"] >= 0 and s["desktop_id"] == "d1"


def test_stop_sets_the_cancel_event_the_run_watches():
    tasks = Tasks()

    def run(t):
        assert t.cancel.wait(5)
        return reply("cancelled")
    t = tasks.start("t", run, lambda t, e: pytest.fail(str(e)))
    assert tasks.stop(t.id) is t
    assert finished(t).status == "cancelled"


def test_a_run_that_raises_ends_with_on_errors_reply():
    tasks = Tasks()

    def run(t):
        raise RuntimeError("the E2B desktop could not start")
    t = finished(tasks.start("t", run, lambda t, e: reply("error")))
    assert t.status == "error" and t.error == "the E2B desktop could not start"


def test_an_unknown_task_says_where_to_look():
    with pytest.raises(ToolError, match="desktop_tasks"):
        Tasks().get("nope")


def test_status_of_reads_either_mcp_version():
    assert status_of(reply("timeout")) == "timeout"
    if not NEW_MCP:
        assert status_of(["no status line"]) == "error"

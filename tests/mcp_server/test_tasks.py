"""legato.mcp_server.tasks: tasks on threads of the server, their states, stopping one, and a failure as a result."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time

import pytest

pytest.importorskip("mcp")
from legato.mcp_server.base import NEW_MCP, ToolError, run_result  # noqa: E402
import legato.mcp_server.tasks as tasks_mod  # noqa: E402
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


def said(status: str, answer: str = "", error: str | None = None):
    text = f"status: {status}\n" + (f"answer: {answer}\n" if answer else "")
    return run_result(text, None, {"status": status, "answer": answer, "error": error})


def banners(monkeypatch) -> list:
    seen: list = []
    monkeypatch.setattr(tasks_mod, "banner", lambda title, text: seen.append((title, text)))
    return seen


def shown(seen: list, n: int, timeout=2.0) -> list:
    for _ in range(int(timeout / 0.01)):
        if len(seen) >= n:
            break
        threading.Event().wait(0.01)
    threading.Event().wait(0.05)                   # and no more than that
    return seen


def test_a_task_that_ends_done_says_so_with_the_first_sentence_of_its_answer(monkeypatch):
    seen, tasks = banners(monkeypatch), Tasks()
    finished(tasks.start("count them", lambda t: said("done", "42 repositories\nListed below"), lambda t, e: None))
    finished(tasks.start("long", lambda t: said("done", "x" * 300), lambda t, e: None))
    finished(tasks.start("\nsay nothing\nmore", lambda t: said("done"), lambda t, e: None))
    assert sorted(shown(seen, 3)) == [("Legato: Done", "42 repositories"),        # sorted: each has its own thread
                                      ("Legato: Done", "It gave no details: say nothing"),
                                      ("Legato: Done", "x" * 109 + "…")]


@pytest.mark.parametrize("answer, first", [
    ("It costs £51.77 and 22 are in stock. I checked the page twice.", "It costs £51.77 and 22 are in stock."),
    ("Dr. Lee wrote it in 1984. It has 12 chapters.", "Dr. Lee wrote it in 1984."),
    ("Done. The price is £51.77. It is in stock.", "Done. The price is £51.77."),
    ("The CEO of Apple Inc. is Tim Cook. I checked.", "The CEO of Apple Inc. is Tim Cook."),
    ("I compared the two (i.e. the hardback and the paperback). 22 are left.",
     "I compared the two (i.e. the hardback and the paperback)."),
    ("word " * 40, "word " * 20 + "word…"),          # cut at 110, after a whole word
    ("Could not find it!\nIt is not listed.", "Could not find it!"), ("", "")])
def test_the_statement_is_the_first_sentence(answer, first):
    assert tasks_mod.statement(answer) == first


def test_a_task_that_could_not_finish_says_why(monkeypatch):
    seen, tasks = banners(monkeypatch), Tasks()

    def run(t):
        raise RuntimeError("no E2B key: run `legato setup --cloud` in a terminal")
    finished(tasks.start("t", run, lambda t, e: said("error", error=t.error)))
    finished(tasks.start("read it", lambda t: said("max_steps", error="max_steps (1) ran out before the model called "
                                                                      "done"), lambda t, e: None))
    why = "The page needs a sign-in. I stopped there."
    finished(tasks.start("t", lambda t: said("failed", why, error=why), lambda t, e: None))
    assert sorted(shown(seen, 3)) == [
        ("Legato: Not finished", "It ran out of steps: read it"),
        ("Legato: Not finished", "The page needs a sign-in."),
        ("Legato: Not finished", "no E2B key: run `legato setup --cloud` in a terminal")]


@pytest.mark.skipif(not NEW_MCP, reason="a reply of mcp 1 has no error field")
def test_an_error_keeps_the_fix_that_comes_after_its_first_sentence(monkeypatch):
    seen, tasks = banners(monkeypatch), Tasks()
    error = "HTTP 402: Insufficient credits. Add more at https://example.com/credits"
    finished(tasks.start("t", lambda t: said("error", "what it said before", error), lambda t, e: None))
    assert shown(seen, 1) == [("Legato: Not finished", error)]


@pytest.mark.parametrize("status, words", [
    ("max_steps", "It ran out of steps: t"), ("timeout", "It ran out of time: t"),
    ("max_requests", "It used up its model calls: t"),
    ("failed", "Your coding agent has the details")])         # a reply with no answer and no error in it
def test_the_reason_is_always_words_for_the_person(monkeypatch, status, words):
    seen, tasks = banners(monkeypatch), Tasks()
    finished(tasks.start("t", lambda t: said(status), lambda t, e: None))
    assert shown(seen, 1) == [("Legato: Not finished", words)]


def test_the_result_does_not_wait_for_the_banner(monkeypatch):
    tasks, closed = Tasks(), threading.Event()
    monkeypatch.setattr(tasks_mod, "banner", lambda title, text: closed.wait(5))
    t = tasks.start("t", lambda t: said("done", "42"), lambda t, e: None)
    assert t.done.wait(2) and t.status == "done" and not closed.is_set()
    closed.set()


def test_a_task_that_was_stopped_shows_nothing(monkeypatch):
    seen, tasks = banners(monkeypatch), Tasks()
    finished(tasks.start("t", lambda t: said("cancelled", error="cancelled"), lambda t, e: None))
    assert shown(seen, 1, timeout=0.3) == []


def test_a_task_stopped_as_the_server_exits_shows_nothing(monkeypatch):
    """Exit sets the task's cancel and then closes its desktop under it, so the run can end in an error instead."""
    seen, tasks = banners(monkeypatch), Tasks()

    def run(t):
        t.cancel.set()
        return said("error", error="the desktop failed: sandbox was not found")
    finished(tasks.start("t", run, lambda t, e: None))
    assert shown(seen, 1, timeout=0.3) == []


def test_the_banner_passes_its_words_as_arguments_and_only_on_a_mac(monkeypatch, no_banners):
    ran: list = []

    def run(cmd, **kw):
        ran.append(cmd)
        raise subprocess.TimeoutExpired(cmd, 5)    # a notification that can't be shown is not the task's failure
    monkeypatch.setattr(tasks_mod.subprocess, "run", run)
    monkeypatch.setattr(sys, "platform", "darwin")
    no_banners("Legato: done", 'it\'s "42" & `rm`')
    (cmd,) = ran
    assert cmd[0] == "osascript" and cmd[-2:] == ["Legato: done", 'it\'s "42" & `rm`']
    assert "42" not in cmd[2] and "Legato" not in cmd[2]
    monkeypatch.setattr(sys, "platform", "linux")
    no_banners("Legato: done", "x")
    assert len(ran) == 1


def handed_off(monkeypatch, reply, status="done", app=True, wait_s=0.0):
    """One cloud task that ends with `reply`: the banners it showed, and the records it left."""
    folder = tasks_mod.handoffs.FOLDER
    if app:
        folder.mkdir(exist_ok=True)
    monkeypatch.setattr(tasks_mod.handoffs, "WAIT_S", wait_s)
    seen, tasks = banners(monkeypatch), Tasks()
    finished(tasks.start("look it up", lambda t: reply, lambda t, e: None, cloud=True))
    return seen, folder


def records(folder) -> list:
    return sorted(p for p in folder.iterdir() if not p.name.startswith(".")) if folder.is_dir() else []


def with_screen(**out):
    from legato.mcp_server.base import Image
    return run_result(f"status: {out['status']}\nanswer: {out['answer']}\n", Image(data=b"a picture", format="jpeg"), out)


def test_a_cloud_task_leaves_a_record_and_the_server_tells_when_no_app_claims_it(monkeypatch):
    answer = "It costs £51.77 and 22 are in stock. I read it on the book's page."
    seen, folder = handed_off(monkeypatch, with_screen(status="done", answer=answer, error=None, page="https://a.example/b"))
    assert shown(seen, 1) == [("Legato: Done", "It costs £51.77 and 22 are in stock.")]
    (one,) = records(folder)
    record = json.loads((one / "result.json").read_text(encoding="utf-8"))
    assert record.pop("ended") == pytest.approx(time.time(), abs=10)
    assert record == {"v": 1, "id": one.name, "task": "look it up", "status": "done", "title": "Done",
                      "statement": "It costs £51.77 and 22 are in stock.", "answer": answer, "error": "",
                      "page": "https://a.example/b" if NEW_MCP else "", "caption": "The last screen", "doubt": ""}
    assert (one / "proof.jpg").read_bytes() == b"a picture" and (one / "claimed").exists()


def test_the_server_says_nothing_when_the_app_claims_the_record(monkeypatch):
    seen, folder = handed_off(monkeypatch, said("done", "42"), wait_s=0.5)
    for _ in range(40):
        if records(folder):
            break
        threading.Event().wait(0.01)
    (one,) = records(folder)
    assert tasks_mod.handoffs.claim(one)                         # as the app does
    assert not tasks_mod.handoffs.claim(one)                     # one winner
    assert shown(seen, 1, timeout=0.8) == []


@pytest.mark.skipif(not NEW_MCP, reason="a reply of mcp 1 has no error field")
def test_an_errors_record_has_its_first_sentence_and_all_of_it(monkeypatch):
    error = "HTTP 402: Insufficient credits. Add more at https://example.com/credits"
    seen, folder = handed_off(monkeypatch, said("error", error=error))
    assert shown(seen, 1) == [("Legato: Not finished", error)]
    record = json.loads((records(folder)[0] / "result.json").read_text(encoding="utf-8"))
    assert (record["title"], record["statement"], record["error"]) == ("Not finished", "HTTP 402: Insufficient credits.", error)
    assert record["caption"] == "" and not (records(folder)[0] / "proof.jpg").exists()


def test_without_the_apps_folder_the_banner_shows_at_once_and_nothing_is_written(monkeypatch):
    seen, folder = handed_off(monkeypatch, said("done", "42"), app=False, wait_s=30)
    assert shown(seen, 1) == [("Legato: Done", "42")] and not folder.exists()


@pytest.mark.parametrize("reason", [OSError("No space left on device"), UnicodeEncodeError("utf-8", "x", 0, 1, "bad")])
def test_a_record_that_cannot_be_written_still_shows_the_banner(monkeypatch, reason):
    def fails(*a, **kw):
        raise reason
    monkeypatch.setattr(tasks_mod.handoffs.Path, "write_text", fails)
    seen, folder = handed_off(monkeypatch, said("done", "42"), wait_s=30)
    assert shown(seen, 1) == [("Legato: Done", "42")] and list(folder.iterdir()) == []


def test_the_person_is_told_before_the_picture_is_looked_for(monkeypatch):
    """Reading screenshots takes seconds, and the session can close meanwhile: the record is whole without it."""
    looking, found = threading.Event(), threading.Event()

    def pick(shots, last, answer, task):
        looking.set()
        assert found.wait(5)
        return b"the one with 51.77", "Shows 51.77", "15.40 is on no screen"
    monkeypatch.setattr(tasks_mod.proof, "pick", pick)
    seen, folder = handed_off(monkeypatch, with_screen(status="done", answer="It costs 51.77.", error=None))
    assert looking.wait(5) and shown(seen, 1) == [("Legato: Done", "It costs 51.77.")] and not found.is_set()
    (one,) = records(folder)
    assert json.loads((one / "result.json").read_text())["caption"] == "The last screen"
    assert (one / "proof.jpg").read_bytes() == b"a picture"
    found.set()
    for t in threading.enumerate():
        if t.name.startswith("legato-task-"):
            t.join(5)
    record = json.loads((one / "result.json").read_text())
    assert (record["caption"], record["doubt"]) == ("Shows 51.77", "15.40 is on no screen")
    assert (one / "proof.jpg").read_bytes() == b"the one with 51.77" and len(seen) == 1
    assert sorted(p.name for p in one.iterdir()) == ["claimed", "proof.jpg", "result.json"]


def test_a_picture_that_cannot_be_chosen_leaves_the_last_screen(monkeypatch):
    def fails(*a):
        raise ValueError("a broken picture")
    monkeypatch.setattr(tasks_mod.proof, "pick", fails)
    seen, folder = handed_off(monkeypatch, with_screen(status="done", answer="42", error=None))
    assert shown(seen, 1) == [("Legato: Done", "42")]
    assert (records(folder)[0] / "proof.jpg").read_bytes() == b"a picture"


def test_a_task_on_this_computer_leaves_no_record(monkeypatch):
    tasks_mod.handoffs.FOLDER.mkdir()
    seen, tasks = banners(monkeypatch), Tasks()
    finished(tasks.start("t", lambda t: said("done", "42"), lambda t, e: None))
    assert shown(seen, 1) == [("Legato: Done", "42")] and records(tasks_mod.handoffs.FOLDER) == []

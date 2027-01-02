"""desktop_run_task(wait=False) with desktop_task, desktop_tasks and desktop_task_stop, on fake cloud desktops: tasks
that run while the client keeps working, and the desktops they leave behind."""
from __future__ import annotations

import asyncio
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
pytest.importorskip("mcp")
import anyio  # noqa: E402
import legato  # noqa: E402
from legato.loop.harness import RunResult  # noqa: E402
from legato.mcp_server import build_server  # noqa: E402
from test_mcp import a_model, png  # noqa: E402
from test_mcp_cloud import Cloud, own_desktop  # noqa: E402


def out(r) -> dict:
    return r.structured_content


def gated(monkeypatch):
    """An agent whose runs wait for `go` (then end done) or for their cancel event (then end cancelled)."""
    import legato.agent
    go, started = threading.Event(), []

    class Agent:
        model = "m"

        def run(self, task, env, cancel=None, **kw):
            started.append(env.name)
            while not go.is_set():
                if cancel is not None and cancel.wait(0.01):
                    return RunResult(task, status="cancelled", error="cancelled", steps=1)
            return RunResult(task, done=True, status="done", answer=f"{task.splitlines()[0]} on {env.name}", steps=2)
    monkeypatch.setattr(legato.agent, "agent_for", lambda env, **kw: Agent())
    return go, started


async def ended(srv, task_id, timeout=5.0):
    for _ in range(int(timeout / 0.02)):
        r = await srv.call_tool("desktop_task", {"task_id": task_id})
        if out(r)["status"] != "running":
            return r
        await asyncio.sleep(0.02)
    raise AssertionError(f"task {task_id} still running")


def test_tasks_run_while_the_client_works_and_report_when_they_end(monkeypatch):
    a_model(monkeypatch)
    go, started = gated(monkeypatch)
    cloud = Cloud()
    srv = build_server(own_desktop, cloud_factory=cloud)

    async def run():
        a = out(await srv.call_tool("desktop_run_task", {"task": "a", "cloud": True, "wait": False}))
        b = out(await srv.call_tool("desktop_run_task", {"task": "b", "cloud": True, "wait": False}))
        assert a["status"] == b["status"] == "running" and a["task_id"] != b["task_id"]
        for _ in range(250):                       # both run at once, each on a desktop of its own
            if len(started) == 2:
                break
            await asyncio.sleep(0.02)
        assert sorted(started) == ["cloud-1", "cloud-2"]
        assert out(await srv.call_tool("desktop_task", {"task_id": a["task_id"]}))["desktop_id"]
        listed = out(await srv.call_tool("desktop_tasks", {}))["tasks"]
        assert [(t["task_id"], t["status"]) for t in listed] == [(a["task_id"], "running"), (b["task_id"], "running")]
        assert all(t["desktop_id"] for t in listed)
        now = out(await srv.call_tool("desktop_task", {"task_id": a["task_id"]}))
        assert now["status"] == "running" and now["desktop_id"] == listed[0]["desktop_id"]
        shot = await srv.call_tool("desktop_screenshot", {"desktop_id": now["desktop_id"]})
        assert not shot.is_error                   # the client can look at a running task's desktop
        go.set()
        done = out(await ended(srv, a["task_id"]))
        assert done["status"] == "done" and done["answer"].startswith("a on cloud-") and done["steps"] == 2
        assert "desktop_id" not in done
        await ended(srv, b["task_id"])
        assert cloud.running == []                 # each desktop closed when its task ended
        return [t["status"] for t in out(await srv.call_tool("desktop_tasks", {}))["tasks"]]
    assert asyncio.run(run()) == ["done", "done"]
    srv.close_left()


def test_only_a_cloud_task_that_was_handed_off_is_asked_to_start_with_its_outcome(monkeypatch):
    a_model(monkeypatch)
    import legato.agent
    from legato.mcp_server.run_task import OUTCOME_NOTE
    asked = []

    class Agent:
        model = "m"

        def run(self, task, env, **kw):
            asked.append(task.endswith(OUTCOME_NOTE))
            return RunResult(task, done=True, status="done", answer="42", steps=1)
    monkeypatch.setattr(legato.agent, "agent_for", lambda env, **kw: Agent())
    env = legato.attach(screenshot=png, execute=lambda a: None, fixed_wait_s=0.0)
    srv = build_server(lambda res: (None, env), cloud_factory=Cloud())

    async def run():
        for cloud, wait in ((True, False), (True, True), (False, False)):
            r = out(await srv.call_tool("desktop_run_task", {"task": "t", "cloud": cloud, "wait": wait}))
            if not wait:
                await ended(srv, r["task_id"])
    asyncio.run(run())
    assert asked == [True, False, False]
    srv.close_left()


def test_only_a_cloud_task_that_was_handed_off_leaves_a_record_for_the_app(monkeypatch):
    a_model(monkeypatch)
    from legato.mcp_server import handoffs
    gated(monkeypatch)[0].set()
    handoffs.FOLDER.mkdir()
    env = legato.attach(screenshot=png, execute=lambda a: None, fixed_wait_s=0.0)
    env.name = "here"
    srv = build_server(lambda res: (None, env), cloud_factory=Cloud())

    async def run():
        ids = []
        for cloud, wait in ((False, False), (True, True), (True, False)):
            r = out(await srv.call_tool("desktop_run_task", {"task": "t", "cloud": cloud, "wait": wait}))
            if not wait:
                await ended(srv, r["task_id"])
                ids.append(r["task_id"])
        for _ in range(200):                       # written just after the result
            if (left := [p for p in handoffs.FOLDER.iterdir() if p.name in ids]):
                return ids[-1], left
            await asyncio.sleep(0.01)
    handed_off, left = asyncio.run(run())
    assert [p.name for p in left] == [handed_off] and (left[0] / "proof.jpg").stat().st_size > 0
    srv.close_left()


@pytest.mark.parametrize("recorded", [False, True])
def test_the_picture_in_the_record_is_the_screenshot_that_shows_the_answer(monkeypatch, tmp_path, recorded):
    """The run's screenshots reach the record, with --record or without, and are let go of after it."""
    a_model(monkeypatch)
    import json
    import legato.agent
    from legato.mcp_server import handoffs, proof, tasks
    handoffs.FOLDER.mkdir()
    seen, kept = [], []

    class Agent:
        model = "m"

        def run(self, task, env, on_step=None, record_dir=None, **kw):
            for i in range(3):
                path = Path(record_dir) / f"turn-{i}.png"
                path.write_bytes(b"shot %d" % i)
                on_step(i, [], {"screenshot": str(path)})
            return RunResult(task, done=True, status="done", answer="It costs 51.77.", steps=3)
    monkeypatch.setattr(legato.agent, "agent_for", lambda env, **kw: Agent())
    monkeypatch.setattr(proof, "pick", lambda shots, last, answer, task: seen.append((list(shots), answer)) or (b"chosen", "Shows 51.77", ""))
    start = tasks.Tasks.start
    monkeypatch.setattr(tasks.Tasks, "start", lambda *a, **kw: kept.append(start(*a, **kw)) or kept[-1])
    srv = build_server(own_desktop, cloud_factory=Cloud(), record=str(tmp_path / "rec") if recorded else None)

    async def run():
        await ended(srv, out(await srv.call_tool("desktop_run_task", {"task": "t", "cloud": True, "wait": False}))["task_id"])
    asyncio.run(run())
    while left := [t for t in threading.enumerate() if t.name.startswith("legato-task-")]:      # the task, then its picture
        left[0].join(5)
    assert seen == [([b"shot 0", b"shot 1", b"shot 2"], "It costs 51.77.")] and not kept[0].shots
    (folder,) = handoffs.FOLDER.iterdir()
    assert (folder / "proof.jpg").read_bytes() == b"chosen"
    assert json.loads((folder / "result.json").read_text())["caption"] == "Shows 51.77"
    assert not recorded or len(list((tmp_path / "rec").rglob("*run_step.png"))) == 3
    srv.close_left()


def test_stop_ends_a_task_and_closes_the_desktop_it_opened(monkeypatch):
    a_model(monkeypatch)
    gated(monkeypatch)
    cloud = Cloud()
    srv = build_server(own_desktop, cloud_factory=cloud)

    async def run():
        t = out(await srv.call_tool("desktop_run_task", {"task": "t", "cloud": True, "wait": False}))["task_id"]
        said = (await srv.call_tool("desktop_task_stop", {"task_id": t})).content[0].text
        assert "stopping" in said or "cancelled" in said
        r = out(await ended(srv, t))
        again = (await srv.call_tool("desktop_task_stop", {"task_id": t})).content[0].text
        return r, again
    r, again = asyncio.run(run())
    assert r["status"] == "cancelled" and "desktop_id" not in r
    assert "already ended: cancelled" in again
    assert cloud.running == []


def test_a_task_whose_desktop_cannot_start_ends_with_the_error(monkeypatch):
    a_model(monkeypatch)
    gated(monkeypatch)

    def no_cloud(res):
        raise RuntimeError("no E2B key: run `legato setup --cloud` in a terminal")
    srv = build_server(own_desktop, cloud_factory=no_cloud)

    async def run():
        t = out(await srv.call_tool("desktop_run_task", {"task": "t", "cloud": True, "wait": False}))["task_id"]
        r = await ended(srv, t)
        return r, out(await srv.call_tool("desktop_tasks", {}))["tasks"][0]
    r, listed = asyncio.run(run())
    assert r.is_error and out(r)["status"] == "error" and "legato setup --cloud" in out(r)["error"]
    assert listed["status"] == "error" and "legato setup --cloud" in listed["error"]


def test_server_exit_stops_running_tasks_and_closes_their_desktops(monkeypatch):
    a_model(monkeypatch)
    _, started = gated(monkeypatch)
    cloud = Cloud()
    srv = build_server(own_desktop, cloud_factory=cloud)

    async def run():
        t = out(await srv.call_tool("desktop_run_task", {"task": "t", "cloud": True, "wait": False}))["task_id"]
        while not started:
            await asyncio.sleep(0.01)
        srv.close_left()
        return out(await ended(srv, t))
    assert asyncio.run(run())["status"] == "cancelled"
    assert cloud.opened == ["cloud-1"] and cloud.running == []


def test_one_running_task_per_desktop_and_unknown_tasks(monkeypatch):
    a_model(monkeypatch)
    go, _ = gated(monkeypatch)
    env = legato.attach(screenshot=png, execute=lambda a: None, fixed_wait_s=0.0)
    env.name = "mine"
    srv = build_server(lambda res: (None, env))

    async def run():
        did = (await srv.call_tool("desktop_open", {})).content[0].text.split()[1]
        t = out(await srv.call_tool("desktop_run_task", {"task": "t", "desktop_id": did, "wait": False}))
        assert t["desktop_id"] == did
        for wait in (False, True):
            with pytest.raises(Exception, match="is running on desktop"):
                await srv.call_tool("desktop_run_task", {"task": "u", "desktop_id": did, "wait": wait})
        with pytest.raises(Exception, match="desktop_tasks"):
            await srv.call_tool("desktop_task", {"task_id": "nope"})
        go.set()
        r = out(await ended(srv, t["task_id"]))
        return r
    r = asyncio.run(run())
    assert r["status"] == "done" and "desktop_id" not in r     # the client's own desktop stays the client's
    srv.close_left()


def test_at_most_max_tasks_run_at_once(monkeypatch):
    a_model(monkeypatch)
    go, _ = gated(monkeypatch)
    cloud = Cloud()
    srv = build_server(own_desktop, cloud_factory=cloud, max_tasks=2)
    start = {"task": "t", "cloud": True, "wait": False}

    async def run():
        a = out(await srv.call_tool("desktop_run_task", start))["task_id"]
        b = out(await srv.call_tool("desktop_run_task", start))["task_id"]
        with pytest.raises(Exception, match=rf"2 tasks are running \({a}, {b}\).*--max-tasks"):
            await srv.call_tool("desktop_run_task", start)
        await srv.call_tool("desktop_task_stop", {"task_id": a})
        await ended(srv, a)
        c = out(await srv.call_tool("desktop_run_task", start))["task_id"]   # one ended: room for another
        go.set()
        for t in (b, c):
            await ended(srv, t)
        return len(out(await srv.call_tool("desktop_tasks", {}))["tasks"])
    assert asyncio.run(run()) == 3
    srv.close_left()
    with pytest.raises(ValueError, match="max_tasks"):
        build_server(own_desktop, max_tasks=0)


def test_max_tasks_flag(monkeypatch):
    from legato import mcp_server, providers
    built = {}
    monkeypatch.setattr(providers, "load", lambda spec: lambda w, h: (None, None))
    monkeypatch.setattr(providers, "warm", lambda spec: None)
    monkeypatch.setattr(mcp_server.cli, "build_server", lambda factory, **kw: built.update(kw) or
                        type("S", (), {"run": lambda self: None})())
    mcp_server.main(["--sandbox", "local", "--max-tasks", "8"])
    assert built["max_tasks"] == 8
    with pytest.raises(SystemExit):
        mcp_server.main(["--sandbox", "local", "--max-tasks", "0"])


def test_keep_leaves_a_done_tasks_desktop_open_for_follow_up(monkeypatch):
    a_model(monkeypatch)
    go, _ = gated(monkeypatch)
    go.set()
    cloud = Cloud()
    srv = build_server(own_desktop, cloud_factory=cloud)

    async def run():
        t = out(await srv.call_tool("desktop_run_task", {"task": "t", "cloud": True, "wait": False, "keep": True}))
        r = out(await ended(srv, t["task_id"]))
        assert r["desktop_id"] and cloud.running == ["cloud-1"]
        await srv.call_tool("desktop_close", {"desktop_id": r["desktop_id"]})
    asyncio.run(run())
    assert cloud.running == []


def test_desktop_task_wait_replies_when_the_task_ends_and_other_calls_are_answered_meanwhile(monkeypatch):
    a_model(monkeypatch)
    go, _ = gated(monkeypatch)
    srv = build_server(own_desktop, cloud_factory=Cloud())

    async def run():
        t = out(await srv.call_tool("desktop_run_task", {"task": "t", "cloud": True, "wait": False}))["task_id"]
        waiting = asyncio.ensure_future(srv.call_tool("desktop_task", {"task_id": t, "wait": True}))
        await asyncio.sleep(0.4)
        assert not waiting.done()                  # no "running" reply: it answers once, at the end
        listed = out(await srv.call_tool("desktop_tasks", {}))["tasks"]
        assert [x["status"] for x in listed] == ["running"]
        go.set()
        r = out(await asyncio.wait_for(waiting, 5))
        again = out(await srv.call_tool("desktop_task", {"task_id": t, "wait": True}))   # ended: at once
        return r, again
    r, again = asyncio.run(run())
    assert r["status"] == "done" and r["answer"].startswith("t on cloud-") and r == again
    srv.close_left()


def test_a_wait_the_client_gives_up_on_ends_and_the_task_runs_on(monkeypatch):
    a_model(monkeypatch)
    go, _ = gated(monkeypatch)
    srv = build_server(own_desktop, cloud_factory=Cloud())

    async def run():
        t = out(await srv.call_tool("desktop_run_task", {"task": "t", "cloud": True, "wait": False}))["task_id"]
        with anyio.move_on_after(0.3) as scope:    # as the server cancels a request: through its cancel scope
            await srv.call_tool("desktop_task", {"task_id": t, "wait": True})
        assert scope.cancelled_caught
        still = out(await srv.call_tool("desktop_task", {"task_id": t}))["status"]
        go.set()
        return still, out(await ended(srv, t))["status"]
    assert asyncio.run(run()) == ("running", "done")
    srv.close_left()


def test_only_the_reply_that_starts_a_task_says_how_to_be_told_its_result(monkeypatch):
    a_model(monkeypatch)
    go, _ = gated(monkeypatch)
    srv = build_server(own_desktop, cloud_factory=Cloud())

    async def run():
        first = await srv.call_tool("desktop_run_task", {"task": "t", "cloud": True, "wait": False})
        t = out(first)["task_id"]
        later = await srv.call_tool("desktop_task", {"task_id": t})
        go.set()
        await ended(srv, t)
        return t, first.content[0].text, later.content[0].text
    t, first, later = asyncio.run(run())
    assert f'start a background agent now whose only job is to call desktop_task(task_id="{t}", wait=true)' in first
    assert "background agent" not in later and "status: running" in later
    srv.close_left()

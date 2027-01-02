"""desktop_run_task(cloud=True) on fake cloud desktops: a fresh one per task, whatever the server's own desktop is."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
pytest.importorskip("mcp")
import legato  # noqa: E402
from legato.loop.harness import RunResult  # noqa: E402
from legato.mcp_server import build_server  # noqa: E402
from test_mcp import a_model, png  # noqa: E402


class Cloud:
    """A fake cloud provider: each call starts a desktop, recorded until it is closed."""

    def __init__(self):
        self.opened, self.closed = [], []

    def __call__(self, res):
        name = f"cloud-{len(self.opened) + 1}"
        self.opened.append(name)

        class Handle:
            def kill(_):
                self.closed.append(name)
        env = legato.attach(screenshot=lambda: png(*res), execute=lambda a: None, fixed_wait_s=0.0)
        env.name = name
        return Handle(), env

    @property
    def running(self) -> list[str]:
        return [n for n in self.opened if n not in self.closed]


def own_desktop(res):
    pytest.fail("a cloud task opened the server's own desktop")


def scripted(monkeypatch, status="done", answer="42"):
    """Every run ends with `status` and says which desktop it ran on."""
    import legato.agent
    ran = []

    class Agent:
        model = "m"

        def run(self, task, env, **kw):
            ran.append(env.name)
            return RunResult(task, done=status == "done", status=status, answer=answer, steps=1,
                             error=None if status == "done" else "it went wrong")
    monkeypatch.setattr(legato.agent, "agent_for", lambda env, **kw: Agent())
    return ran


def test_a_cloud_task_gets_a_fresh_cloud_desktop_and_closes_it_when_it_ends(monkeypatch):
    a_model(monkeypatch)
    ran = scripted(monkeypatch)
    cloud = Cloud()
    srv = build_server(own_desktop, cloud_factory=cloud)

    async def go():
        tool = next(t for t in await srv.list_tools() if t.name == "desktop_run_task")
        assert "cloud=True" in tool.description
        first = await srv.call_tool("desktop_run_task", {"task": "t", "cloud": True})
        assert cloud.running == []              # closed once the task ended
        second = await srv.call_tool("desktop_run_task", {"task": "t", "cloud": True, "keep": True})
        return first, second
    first, second = asyncio.run(go())
    assert ran == ["cloud-1", "cloud-2"]
    assert first.structured_content["status"] == "done" and "desktop_id" not in first.structured_content
    assert second.structured_content["desktop_id"] and cloud.running == ["cloud-2"]   # keep=True: for follow-up
    srv.close_left()
    assert cloud.running == []


def test_a_cloud_tasks_reply_has_the_page_it_ended_on(monkeypatch):
    """Only a cloud task's, and nothing where it is not known."""
    a_model(monkeypatch)
    scripted(monkeypatch)
    from legato.mcp_server import run_task
    pages = {"cloud-1": "https://example.com/a", "cloud-2": ""}
    monkeypatch.setattr(run_task, "current_page", lambda env: pages[env.name])
    env = legato.attach(screenshot=png, execute=lambda a: None, fixed_wait_s=0.0)
    env.name = "here"
    srv = build_server(lambda res: (None, env), cloud_factory=Cloud())

    async def go():
        return [await srv.call_tool("desktop_run_task", {"task": "t", "cloud": c}) for c in (True, True, False)]
    known, unknown, here = asyncio.run(go())
    assert known.structured_content["page"] == "https://example.com/a"
    assert "answer: 42\npage: https://example.com/a\n" in known.content[0].text
    for r in (unknown, here):
        assert "page" not in r.structured_content and "page:" not in r.content[0].text
    srv.close_left()


def test_a_cloud_task_on_a_background_server_still_gets_a_cloud_desktop(monkeypatch):
    a_model(monkeypatch)
    ran = scripted(monkeypatch)
    cloud = Cloud()
    srv = build_server(own_desktop, cloud_factory=cloud, background=lambda app: pytest.fail("opened a Mac window"))
    r = asyncio.run(srv.call_tool("desktop_run_task", {"task": "t", "cloud": True, "keep": True}))
    assert ran == ["cloud-1"] and r.structured_content["desktop_id"]
    srv.close_left()


def test_a_cloud_task_that_fails_closes_its_desktop(monkeypatch):
    a_model(monkeypatch)
    scripted(monkeypatch, status="failed")
    cloud = Cloud()
    srv = build_server(own_desktop, cloud_factory=cloud)
    r = asyncio.run(srv.call_tool("desktop_run_task", {"task": "t", "cloud": True}))
    assert r.is_error and r.structured_content["status"] == "failed" and "desktop_id" not in r.structured_content
    assert cloud.opened == ["cloud-1"] and cloud.running == []


@pytest.mark.parametrize("status", ["done", "failed"])
def test_the_answer_is_kept_when_the_last_screenshot_fails(monkeypatch, status):
    """The desktop can go away as the task ends: what the run found is still the reply, without a picture."""
    a_model(monkeypatch)
    import legato.agent
    gone, closed = [], []

    def screenshot():
        if gone:
            raise RuntimeError("the desktop went away")
        return png()

    class Agent:
        model = "m"

        def run(self, task, env, **kw):
            gone.append(True)
            return RunResult(task, done=status == "done", failed=status == "failed", status=status, answer="42", steps=2)
    monkeypatch.setattr(legato.agent, "agent_for", lambda env, **kw: Agent())
    handle = type("Handle", (), {"kill": lambda self: closed.append(True)})
    env = legato.attach(screenshot=screenshot, execute=lambda a: None, fixed_wait_s=0.0)
    srv = build_server(own_desktop, cloud_factory=lambda res: (handle(), env))
    r = asyncio.run(srv.call_tool("desktop_run_task", {"task": "t", "cloud": True}))
    assert (r.structured_content["status"], r.structured_content["answer"]) == (status, "42")
    assert [c.type for c in r.content] == ["text"] and "no final screenshot" in r.content[0].text
    assert closed == [True]


def test_cloud_takes_no_desktop_id_and_a_missing_key_says_how_to_save_one(monkeypatch, own_config):
    a_model(monkeypatch)
    scripted(monkeypatch)
    from legato.mcp_server.server import e2b_factory
    from types import SimpleNamespace
    monkeypatch.setitem(sys.modules, "e2b_desktop", SimpleNamespace(Sandbox=SimpleNamespace(
        create=lambda **kw: pytest.fail("E2B was called without a key"))))
    env = legato.attach(screenshot=png, execute=lambda a: None, fixed_wait_s=0.0)
    srv = build_server(lambda res: (None, env), cloud_factory=e2b_factory)

    async def go():
        did = (await srv.call_tool("desktop_open", {})).content[0].text.split()[1]
        with pytest.raises(Exception, match="leave out desktop_id"):
            await srv.call_tool("desktop_run_task", {"task": "t", "cloud": True, "desktop_id": did})
        with pytest.raises(Exception, match="legato setup --cloud"):
            await srv.call_tool("desktop_run_task", {"task": "t", "cloud": True})
    asyncio.run(go())
    srv.close_left()


def test_the_server_says_when_to_use_the_cloud_only_where_a_task_can_run_there(monkeypatch):
    note = "Where a task runs: somewhere."
    assert note not in build_server(own_desktop, cloud_about=note).instructions       # no model: no desktop_run_task
    a_model(monkeypatch)
    assert build_server(own_desktop, cloud_about=note).instructions.endswith(note)
    assert "Where a task runs" not in build_server(own_desktop).instructions
    only_safari = build_server(own_desktop, cloud_about=note, background=lambda app: pytest.fail("opened an app"),
                               allowed_apps=("com.apple.Safari",))
    assert note not in only_safari.instructions                                       # cloud=True is off there


def test_legato_mcp_gives_the_cloud_note_to_a_background_server_with_a_cloud_to_use(monkeypatch):
    import sys

    from legato import mcp_server
    built = {}
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(mcp_server.cli, "build_server", lambda factory, **kw: built.update(kw) or
                        type("S", (), {"run": lambda self: None})())

    def note(*argv):
        built.clear()
        assert mcp_server.main([*argv, "--yes"]) == 0
        return built["cloud_about"]
    monkeypatch.setattr(mcp_server.cli, "_has_e2b", lambda: True)
    assert note("--background") == ""                            # no cloud key saved: cloud=True would only fail
    monkeypatch.setenv("E2B_API_KEY", "k")
    monkeypatch.setattr(mcp_server.cli, "_has_e2b", lambda: False)
    assert note("--background") == ""                            # a key but no E2B package: the same
    monkeypatch.setattr(mcp_server.cli, "_has_e2b", lambda: True)
    said = note("--background")
    assert "cloud=True" in said and "signed in" in said and "must run on this Mac" in said
    assert note("--local") == ""                                 # the note is about a Mac worked in the background
    monkeypatch.delenv("E2B_API_KEY")
    assert note("--background", "--cloud", "docker") == said     # a cloud that needs no key


def test_a_cloud_task_without_the_e2b_package_says_how_to_install_it(monkeypatch):
    """A key saved with `legato setup --cloud` and no package: the task failed with "No module named 'e2b_desktop'"."""
    a_model(monkeypatch)
    scripted(monkeypatch)
    from legato.mcp_server.server import e2b_factory
    monkeypatch.setenv("E2B_API_KEY", "k")
    monkeypatch.setitem(sys.modules, "e2b_desktop", None)        # importing it raises ImportError, as when missing
    srv = build_server(own_desktop, cloud_factory=e2b_factory)
    with pytest.raises(Exception, match=r'pip install "legatolabs\[e2b\]"'):
        asyncio.run(srv.call_tool("desktop_run_task", {"task": "t", "cloud": True}))
    t = asyncio.run(srv.call_tool("desktop_run_task", {"task": "t", "cloud": True, "wait": False}))

    async def end():
        return await srv.call_tool("desktop_task", {"task_id": t.structured_content["task_id"], "wait": True})
    assert 'pip install "legatolabs[e2b]"' in asyncio.run(end()).structured_content["error"]
    srv.close_left()

"""The MCP server's tools on a fake desktop: open, act (returns the settled screen), screenshot, shell, close."""
import asyncio
import struct
import sys
import zlib
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
pytest.importorskip("mcp")
import legato  # noqa: E402
from legato.mcp_server import build_server  # noqa: E402


def png(w=64, h=40):
    raw = b"".join(b"\x00" + b"\xff\xff\xff" * w for _ in range(h))
    ch = lambda t, d: struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)  # noqa: E731
    return (b"\x89PNG\r\n\x1a\n" + ch(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + ch(b"IDAT", zlib.compress(raw)) + ch(b"IEND", b""))


def kinds(result):
    return [c.type for c in result.content]


def test_open_act_screenshot_close():
    done, killed = [], []

    class Box:
        def kill(self):
            killed.append(True)

    def factory(res):
        return Box(), legato.attach(screenshot=lambda: png(*res), execute=lambda a: done.append(a), fixed_wait_s=0.0)

    srv = build_server(factory)

    async def go():
        names = {t.name for t in await srv.list_tools()}
        assert names == {"desktop_open", "desktop_act", "desktop_screenshot", "desktop_read", "desktop_wait",
                         "desktop_focus", "desktop_verify", "desktop_shell", "desktop_run_task", "desktop_task",
                         "desktop_tasks", "desktop_task_stop", "desktop_close"}
        r = await srv.call_tool("desktop_open", {"width": 64, "height": 40})
        assert kinds(r) == ["text", "image"]
        did = r.content[0].text.split()[1]
        r = await srv.call_tool("desktop_act", {"desktop_id": did, "action": "left_click", "x": 10, "y": 20})
        assert kinds(r) == ["text", "image"] and "click (10, 20)" in r.content[0].text
        r = await srv.call_tool("desktop_act", {"desktop_id": did, "action": "key", "keys": "ctrl+s"})
        assert done[-1].keys == "ctrl+s"
        with pytest.raises(Exception, match="unknown action"):
            await srv.call_tool("desktop_act", {"desktop_id": did, "action": "fly"})
        assert kinds(await srv.call_tool("desktop_screenshot", {"desktop_id": did})) == ["image"]
        r = await srv.call_tool("desktop_close", {"desktop_id": did})
        assert "closed" in r.content[0].text and killed == [True]
    asyncio.run(go())
    assert [(a.type, a.x, a.y) for a in done[:1]] == [("click", 10, 20)]


@pytest.mark.parametrize("key,ceiling,first", [("", None, "desktop_open"), ("configured", 0, "desktop_open"),
                                               ("configured", None, "desktop_run_task")])
def test_gui_tool_discovery_reflects_usable_default_model(tmp_path, monkeypatch, key, ceiling, first):
    from legato import config
    monkeypatch.setenv("LEGATO_CONFIG", str(tmp_path / "config.json"))
    for var in ("LEGATO_API_KEY", "LEGATO_MODEL", "LEGATO_BASE_URL", "OPENAI_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    config.save(config.Config(provider="openai", model="gpt-test", base_url="https://api.openai.com/v1", api_key=key))
    srv = build_server(lambda res: pytest.fail("discovery opened a desktop"), max_requests_per_task=ceiling)
    descriptions = {t.name: t.description for t in asyncio.run(srv.list_tools())}
    assert descriptions[first].startswith(f"Start a GUI task with {first}")


def test_act_can_return_the_window_outline_after_input(tmp_path, monkeypatch):
    import legato.mcp_server as m
    actions = []
    env = legato.attach(screenshot=png, execute=actions.append, fixed_wait_s=0)
    def read(*, max_chars):
        assert actions[-1].keys == "Tab" and max_chars == 8000
        return 'window "Invoice"\n- textbox "Total": "42"'
    env.read = read
    srv = build_server(lambda res: (None, env), record=str(tmp_path))
    async def go():
        did = (await srv.call_tool("desktop_open", {})).content[0].text.split()[1]
        monkeypatch.setattr(m.screen, "to_image", lambda *args: pytest.fail("encoded an image for a text reply"))
        args = {"desktop_id": did, "observation": "text", "action": "key", "keys": "Tab"}
        reply = await srv.call_tool("desktop_act", args)
        assert kinds(reply) == ["text"] and '- textbox "Total": "42"' in reply.content[0].text
        assert (tmp_path / did / "0002-key.png").read_bytes() == png()
    asyncio.run(go())
    assert len(actions) == 1


@pytest.mark.parametrize("reader", ["absent", "empty", "empty tree", "failed"])
def test_act_returns_settled_pixels_when_outline_unavailable(reader):
    actions, grabs = [], []
    def grab():
        grabs.append(True)
        return png()
    env = legato.attach(screenshot=grab, execute=actions.append, fixed_wait_s=0)
    def read(*, max_chars):
        if reader == "failed":
            raise RuntimeError("Window closed")
        if reader == "empty tree":
            return 'window "Canvas"\n(no text: the window\'s Accessibility tree is empty; use a screenshot)'
        return "  "
    if reader != "absent":
        env.read = read
    srv = build_server(lambda res: (None, env))
    async def go():
        did = (await srv.call_tool("desktop_open", {})).content[0].text.split()[1]
        reply = await srv.call_tool("desktop_act", {"desktop_id": did, "observation": "text", "action": "drag",
                                                    "x": 1, "y": 2, "end_x": 3, "end_y": 4})
        assert kinds(reply) == ["text", "image"] and "settled screenshot" in reply.content[0].text
    asyncio.run(go())
    assert [(a.type, a.x, a.y, a.x2, a.y2) for a in actions] == [("drag", 1, 2, 3, 4)]
    assert len(grabs) == 2


def test_slow_windows_action_reader_falls_back_without_repeating_input(monkeypatch):
    import legato.mcp_server as m
    actions, timeouts = [], []
    env = legato.attach(screenshot=png, execute=actions.append, fixed_wait_s=0)
    def slow(command, timeout_s):
        timeouts.append(timeout_s)
        return f"[exit timeout after {timeout_s:g} s]"
    env.shell = slow
    monkeypatch.setattr(m.state, "windows_screen", lambda env: True)
    srv = build_server(lambda res: (None, env))
    async def go():
        did = (await srv.call_tool("desktop_open", {})).content[0].text.split()[1]
        reply = await srv.call_tool("desktop_act", {"desktop_id": did, "action": "key",
                                                    "keys": "Return", "observation": "text"})
        assert kinds(reply) == ["text", "image"] and "settled screenshot" in reply.content[0].text
    asyncio.run(go())
    assert timeouts == [5.0] and len(actions) == 1


def test_action_read_honors_a_persons_stop_without_returning_pixels():
    from legato.safety import Stopped
    calls = []
    env = legato.attach(screenshot=png, execute=calls.append, fixed_wait_s=0)
    def read(*, max_chars):
        raise Stopped("manual stop")
    env.read = read
    srv = build_server(lambda res: (None, env))
    async def go():
        did = (await srv.call_tool("desktop_open", {})).content[0].text.split()[1]
        result = await srv.call_tool("desktop_act", {"desktop_id": did, "observation": "text",
                                                     "action": "click", "x": 1, "y": 2})
        assert kinds(result) == ["text"] and "stopped" in result.content[0].text
    asyncio.run(go())
    assert len(calls) == 1


def test_record(tmp_path):
    import json

    def factory(res):
        return None, legato.attach(screenshot=lambda: png(*res), execute=lambda a: None, fixed_wait_s=0.0)

    srv = build_server(factory, record=str(tmp_path))

    async def go():
        r = await srv.call_tool("desktop_open", {"width": 64, "height": 40})
        did = r.content[0].text.split()[1]
        await srv.call_tool("desktop_act", {"desktop_id": did, "action": "click", "x": 1, "y": 2})
        await srv.call_tool("desktop_close", {"desktop_id": did})
        return did
    did = asyncio.run(go())
    log = [json.loads(line) for line in (tmp_path / did / "log.jsonl").read_text().splitlines()]
    assert [e["event"] for e in log] == ["open", "click", "close"]
    assert (tmp_path / did / log[1]["screenshot"]).read_bytes().startswith(b"\x89PNG")


def test_shell(tmp_path):
    import json

    sent = []

    def with_shell(res):
        env = legato.attach(screenshot=lambda: png(*res), execute=lambda a: None, fixed_wait_s=0.0)
        env.shell = lambda cmd, timeout_s: sent.append((cmd, timeout_s)) or "hi\n[exit 0]\n"
        return None, env

    def no_shell(res):
        return None, legato.attach(screenshot=lambda: png(*res), execute=lambda a: None, fixed_wait_s=0.0)

    async def go():
        srv = build_server(with_shell, record=str(tmp_path))
        did = (await srv.call_tool("desktop_open", {"width": 64, "height": 40})).content[0].text.split()[1]
        r = await srv.call_tool("desktop_shell", {"desktop_id": did, "command": "echo hi", "timeout_s": 9999})
        assert r.content[0].text == "hi\n[exit 0]\n"
        assert sent == [("echo hi", 300.0)]
        log = [json.loads(line) for line in (tmp_path / did / "log.jsonl").read_text().splitlines()]
        assert log[-1]["event"] == "shell" and log[-1]["command"] == "echo hi"
        srv = build_server(no_shell)
        did = (await srv.call_tool("desktop_open", {"width": 64, "height": 40})).content[0].text.split()[1]
        with pytest.raises(Exception, match="no shell"):
            await srv.call_tool("desktop_shell", {"desktop_id": did, "command": "ls"})
    asyncio.run(go())


def test_launch_command():
    from legato.mcp_server import launch_command
    assert launch_command("darwin", app="TextEdit") == "open -a TextEdit"
    assert launch_command("darwin", url="https://a.b/c d") == "open 'https://a.b/c d'"
    assert launch_command("linux", app="xterm") == "nohup xterm >/dev/null 2>&1 &"
    assert launch_command("linux", url="http://h:3000").startswith("(xdg-open http://h:3000 || firefox-esr")
    assert launch_command("win32", url="https://a.b") == "Start-Process 'https://a.b'"
    assert launch_command("win32", app="notepad") == "Start-Process notepad"


def test_open_with_app_waits_for_its_window():
    frames = {"n": 0}
    sent = []

    def screen():                       # blank until the app is started, then two frames while it draws
        if sent:
            frames["n"] += 1
        return png(64, 40) if not sent else png(64, 41) if frames["n"] < 3 else png(64, 42)

    def factory(res):
        env = legato.attach(screenshot=screen, execute=lambda a: None, fixed_wait_s=0.0)
        env.shell = lambda cmd, timeout_s: sent.append(cmd) or "[exit 0]\n"
        return None, env

    def failing(res):
        env = legato.attach(screenshot=lambda: png(64, 40), execute=lambda a: None, fixed_wait_s=0.0)
        env.shell = lambda cmd, timeout_s: "nohup: xcalc: not found\n[exit 127]\n"
        return None, env

    async def go():
        r = await build_server(factory).call_tool("desktop_open", {"width": 64, "height": 40, "app": "xterm"})
        assert sent == ["nohup xterm >/dev/null 2>&1 &"]
        assert "started xterm" in r.content[0].text and r.content[0].text.split()[2] == "(64x42)"
        r = await build_server(failing).call_tool("desktop_open", {"width": 64, "height": 40, "app": "xcalc"})
        assert "NOT started" in r.content[0].text and "not found" in r.content[0].text
        r = await build_server(lambda res: (None, legato.attach(screenshot=lambda: png(64, 40),
                                                                execute=lambda a: None))).call_tool(
            "desktop_open", {"width": 64, "height": 40, "url": "https://a.b"})
        assert "no shell" in r.content[0].text
    asyncio.run(go())


def test_screenshots_are_jpeg_unless_png_is_asked():
    import base64

    from legato.mcp_server import to_image

    def factory(res):
        return None, legato.attach(screenshot=lambda: png(*res), execute=lambda a: None, fixed_wait_s=0.0)

    async def first_image(srv):
        r = await srv.call_tool("desktop_open", {"width": 64, "height": 40})
        return r.content[1]

    def mime(c):                                        # mcp 2 says mime_type, mcp 1 mimeType
        return getattr(c, "mime_type", None) or c.mimeType

    jpg = asyncio.run(first_image(build_server(factory)))
    assert mime(jpg) == "image/jpeg" and base64.b64decode(jpg.data).startswith(b"\xff\xd8")
    assert mime(asyncio.run(first_image(build_server(factory, image_format="png")))) == "image/png"
    assert to_image(b"not an image")._mime_type == "image/png"   # sent as it came
    with pytest.raises(ValueError):
        build_server(factory, image_format="gif")


def test_fixed_wait_flag(monkeypatch):
    from legato import mcp_server, providers
    built = {}
    env = legato.attach(screenshot=lambda: png(), execute=lambda a: None)
    monkeypatch.setattr(providers, "load", lambda spec: lambda w, h: (None, env))
    monkeypatch.setattr(providers, "warm", lambda spec: None)
    cloud_env = legato.attach(screenshot=lambda: png(), execute=lambda a: None)
    monkeypatch.setattr(providers, "e2b", lambda w, h: (None, cloud_env))
    monkeypatch.setattr(mcp_server.cli, "build_server", lambda factory, **kw: built.update(factory=factory, **kw) or
                        type("S", (), {"run": lambda self: None})())
    mcp_server.main(["--sandbox", "local", "--fixed-wait", "2", "--image-format", "png", "--max-requests-per-task", "5"])
    assert built["max_requests_per_task"] == 5 and built["max_tasks"] == 5
    assert built["factory"]((64, 40))[1].fixed_wait_s == 2.0 and built["image_format"] == "png"
    assert built["cloud_factory"]((64, 40))[1] is cloud_env and cloud_env.fixed_wait_s == 2.0   # cloud=True too
    loaded = []
    yours = legato.attach(screenshot=lambda: png(), execute=lambda a: None)
    monkeypatch.setattr(providers, "load", lambda spec: loaded.append(spec) or (lambda w, h: (None, yours if
                        spec == "my_sandbox:desktop" else env)))
    mcp_server.main(["--sandbox", "local", "--cloud", "my_sandbox:desktop", "--fixed-wait", "1"])
    assert loaded == ["local", "my_sandbox:desktop"]
    assert built["cloud_factory"]((64, 40))[1] is yours and yours.fixed_wait_s == 1.0   # --cloud: Daytona, a VM...
    loaded.clear()
    mcp_server.main(["--sandbox", "my_sandbox:desktop", "--cloud", "my_sandbox:desktop"])
    assert loaded == ["my_sandbox:desktop"] and built["cloud_factory"]((64, 40))[1] is yours  # the server's own
    for bad in ("local", "screen", "nope"):
        with pytest.raises(SystemExit):
            mcp_server.main(["--sandbox", "local", "--cloud", bad])
    bg_mod = __import__("importlib").import_module("legato.desktops.background")
    monkeypatch.setattr(bg_mod, "local", lambda **kw: built.update(local_kw=kw) or env)
    mcp_server.main(["--local", "--wait-scope", "app"])
    built["factory"]((64, 40))
    assert built["local_kw"] == {"wait_scope": "app"}


def test_a_desktop_failure_reaches_the_client_with_its_reason():
    """The MCP library shows only "Error executing tool" for an unexpected exception: the reason must come through."""
    shots = iter([png()])

    def screenshot():
        try:
            return next(shots)
        except StopIteration:
            raise RuntimeError("the window could not be captured") from None

    srv = build_server(lambda res: (None, legato.attach(screenshot=screenshot, execute=lambda a: None,
                                                        fixed_wait_s=0.0)))

    async def go():
        r = await srv.call_tool("desktop_open", {"width": 64, "height": 40})
        did = r.content[0].text.split()[1]
        with pytest.raises(Exception, match="desktop_screenshot failed: the window could not be captured"):
            await srv.call_tool("desktop_screenshot", {"desktop_id": did})
    asyncio.run(go())


def test_a_desktop_that_cannot_start_says_why():
    """On Linux without tkinter, pyautogui exits on import and Legato turns that into an ImportError naming the fix;
    the client saw only "Error executing tool desktop_open"."""
    def no_input(res):
        raise ImportError("pyautogui could not start: You must install tkinter on Linux")

    srv = build_server(no_input)

    async def go():
        with pytest.raises(Exception, match="desktop_open failed: pyautogui could not start: You must install tkinter"):
            await srv.call_tool("desktop_open", {"width": 64, "height": 40})
    asyncio.run(go())


def test_a_missing_extra_names_the_install_command():
    """`legato mcp --local` without the [local] extra: the client gets the pip command, not a bare error."""
    def missing(res):
        raise ImportError('driving this computer needs pyautogui: pip install "legatolabs[local]"')

    srv = build_server(missing)

    async def go():
        with pytest.raises(Exception, match=r'pip install "legatolabs\[local\]"'):
            await srv.call_tool("desktop_open", {"width": 64, "height": 40})
    asyncio.run(go())


def a_model(monkeypatch):
    """A model set up for desktop_run_task: one on this machine, which needs no key."""
    monkeypatch.setenv("LEGATO_MODEL", "m")
    monkeypatch.setenv("LEGATO_BASE_URL", "http://localhost:1/v1")


def test_run_task_reports_its_status_and_a_desktop_error(monkeypatch):
    """desktop_run_task leads with the run's status; a desktop that fails mid-run comes back as status error, not as
    an exception, even when the final screenshot cannot be taken either."""
    a_model(monkeypatch)
    import json
    import legato.agent
    shots, sent = {"n": 0, "fail_after": 99}, []

    def screenshot():
        shots["n"] += 1
        if shots["n"] > shots["fail_after"]:
            raise RuntimeError("the window could not be captured")
        return png()

    def agent_for(env, **kw):
        h = legato.Harness("m", "http://x/v1", "", coords="pixels", model_size=None)

        def chat(msgs, **k):
            sent.append(msgs)
            call = {"action": "left_click", "coordinate": [5, 5]} if len(sent) % 2 else {"action": "done"}
            return {"content": "", "tool_calls": [{"type": "function", "function": {
                "name": "computer", "arguments": json.dumps(call)}}], "usage": {"prompt": 7}, "s": 0.01}
        h.client.chat = chat
        return h
    monkeypatch.setattr(legato.agent, "agent_for", agent_for)
    srv = build_server(lambda res: (None, legato.attach(screenshot=screenshot, execute=lambda a: None,
                                                        fixed_wait_s=0.0)))

    async def go():
        r = await srv.call_tool("desktop_open", {"width": 64, "height": 40})
        did = r.content[0].text.split()[1]
        r = await srv.call_tool("desktop_run_task", {"desktop_id": did, "task": "click it"})
        assert kinds(r) == ["text", "image"] and r.content[0].text.startswith("status: done\n")
        assert r.structured_content["status"] == "done" and r.structured_content["steps"] == 2 and not r.is_error
        assert set(r.structured_content) == {"status", "answer", "seconds", "steps", "error", "cost_usd", "stats"}
        shots["fail_after"] = shots["n"] + 1               # the first screenshot works, the one after the click fails
        r = await srv.call_tool("desktop_run_task", {"desktop_id": did, "task": "click it"})
        assert kinds(r) == ["text"] and r.content[0].text.startswith(
            "status: error\nthe desktop failed: the window could not be captured")
        assert r.is_error and r.structured_content["status"] == "error" and "captured" in r.structured_content["error"]
    asyncio.run(go())


def test_run_task_passes_its_deadline_and_says_status_in_its_description(monkeypatch):
    a_model(monkeypatch)
    import legato.agent
    from legato.loop.harness import RunResult
    got = []

    class Agent:
        model = "m"

        def run(self, task, env, **kw):
            got.append(kw)
            return RunResult(task, status="timeout", error="the run's deadline passed")
    monkeypatch.setattr(legato.agent, "agent_for", lambda env, **kw: Agent())
    srv = build_server(lambda res: (None, legato.attach(screenshot=lambda: png(*res), execute=lambda a: None,
                                                        fixed_wait_s=0.0)), max_requests_per_task=3)

    async def go():
        tool = next(t for t in await srv.list_tools() if t.name == "desktop_run_task")
        assert "status" in tool.description and "timeout_s" in tool.description
        did = (await srv.call_tool("desktop_open", {"width": 64, "height": 40})).content[0].text.split()[1]
        r = await srv.call_tool("desktop_run_task", {"desktop_id": did, "task": "t", "timeout_s": 90, "max_requests": 5})
        assert r.content[0].text.startswith("status: timeout\n") and r.is_error            # a client can branch on it
        assert r.structured_content["status"] == "timeout"
        assert tool.output_schema["required"] == ["status", "answer", "seconds", "steps", "error", "cost_usd", "stats"]
        await srv.call_tool("desktop_run_task", {"desktop_id": did, "task": "t"})
        await srv.call_tool("desktop_run_task", {"desktop_id": did, "task": "t", "max_requests": 1})
        blocked = await srv.call_tool("desktop_run_task", {"task": "t", "max_requests": 0})
        assert blocked.structured_content["status"] == "max_requests" and blocked.structured_content["steps"] == 0
        expired = await srv.call_tool("desktop_run_task", {"desktop_id": did, "task": "t", "timeout_s": 0})
        assert expired.is_error and expired.structured_content["steps"] == 0
    asyncio.run(go())
    assert 0 < got[0]["timeout_s"] <= 90 and got[1]["timeout_s"] is None
    assert [call["max_requests"] for call in got] == [3, 3, 1]


def test_run_task_under_record_keeps_each_step(monkeypatch, tmp_path):
    a_model(monkeypatch)
    import json
    import legato.agent
    sent = []

    def agent_for(env, **kw):
        h = legato.Harness("m", "http://x/v1", "", coords="pixels", model_size=None)

        def chat(msgs, **k):
            sent.append(msgs)
            call = {"action": "left_click", "coordinate": [5, 5]} if len(sent) < 3 else {"action": "done"}
            return {"content": "", "tool_calls": [{"type": "function", "function": {
                "name": "computer", "arguments": json.dumps(call)}}], "usage": {"prompt": 7}, "s": 0.01}
        h.client.chat = chat
        return h
    monkeypatch.setattr(legato.agent, "agent_for", agent_for)
    env = legato.attach(screenshot=lambda: png(64, 40), execute=lambda a: None, fixed_wait_s=0.0)
    # These instance methods belong to the developer who attached the desktop.
    env.observe, env.act = supplied_methods = (env.observe, env.act)
    srv = build_server(lambda res: (None, env), record=str(tmp_path))

    async def go():
        did = (await srv.call_tool("desktop_open", {"width": 64, "height": 40})).content[0].text.split()[1]
        await srv.call_tool("desktop_run_task", {"desktop_id": did, "task": "click it twice"})
        return did
    did = asyncio.run(go())
    assert env.__dict__["observe"] is supplied_methods[0] and env.__dict__["act"] is supplied_methods[1]
    log = [json.loads(line) for line in (tmp_path / did / "log.jsonl").read_text().splitlines()]
    steps = [e for e in log if e["event"] == "run_step"]
    assert [e["event"] for e in log] == ["open", "run_step", "run_step", "run_step", "run_task"]
    assert steps[0]["actions"] == ["click (5, 5)"] and all(e["screenshot"] for e in steps[:2])
    assert (tmp_path / did / steps[0]["screenshot"]).read_bytes().startswith(b"\x89PNG")


def test_risky_actions_on_this_computer_are_refused_unless_the_server_was_started_with_yes(monkeypatch):
    """An MCP server's stdin is its client's pipe, so "ask in the terminal" asked nobody and ran Cmd+Q, a typed rm,
    and the shell and AppleScript steps of desktop_run_task. They are refused now, and the client is told how to
    allow them; `legato mcp --yes` runs them as before."""
    import asyncio

    from legato import mcp_server, providers, safety
    from legato.desktops.local import LocalEnv
    built, real_build = {}, mcp_server.build_server

    class Screen(LocalEnv):
        def __init__(self):
            self.confirm, self.mac, self.mac_cmd = "unset", False, False
    monkeypatch.setattr(providers, "load", lambda spec: lambda w, h: (None, Screen()))
    monkeypatch.setattr(providers, "warm", lambda spec: None)
    cloud_env = legato.attach(screenshot=lambda: png(), execute=lambda a: None)
    monkeypatch.setattr(providers, "e2b", lambda w, h: (None, cloud_env))
    monkeypatch.setattr(mcp_server.cli, "build_server", lambda factory, **kw: built.update(factory=factory, **kw) or
                        type("S", (), {"run": lambda self: None})())
    monkeypatch.setattr(safety.confirm.sys.stdin, "isatty", lambda: False)
    monkeypatch.delenv("LEGATO_CONFIRM", raising=False)
    mcp_server.main(["--sandbox", "local"])
    assert built["factory"]((64, 40))[1].confirm is safety.deny
    mcp_server.main(["--sandbox", "local", "--yes"])
    assert built["factory"]((64, 40))[1].confirm is None

    def refused(a):
        raise safety.Denied("key cmd+q")
    env = legato.attach(screenshot=lambda: png(), execute=refused, fixed_wait_s=0.0)
    env.confirm = safety.deny
    srv = real_build(lambda res: (None, env))

    async def go():
        r = await srv.call_tool("desktop_open", {"width": 64, "height": 40})
        did = r.content[0].text.split("desktop_id: ")[1].split()[0]
        with pytest.raises(Exception, match="refused here.*legato mcp --yes"):
            await srv.call_tool("desktop_act", {"desktop_id": did, "action": "key", "keys": "cmd+q"})
    asyncio.run(go())


def test_open_gives_its_id_and_real_size_as_structured_content_and_the_server_its_version():
    def factory(res):                                   # a real screen: its size is its own
        env = legato.attach(screenshot=lambda: png(96, 72), execute=lambda a: None, fixed_wait_s=0.0)
        env.shell = lambda cmd, timeout_s: "start : not found\n[exit 1]"
        return None, env

    srv = build_server(factory)
    low = getattr(srv, "_lowlevel_server", None) or srv._mcp_server
    assert low.version == legato.__version__

    async def go():
        tool = next(t for t in await srv.list_tools() if t.name == "desktop_open")
        assert "Windows" in tool.description
        r = await srv.call_tool("desktop_open", {})
        assert r.content[0].text.split()[2] == "(96x72)" and "asked for" not in r.content[0].text
        r2 = await srv.call_tool("desktop_open", {"width": 1280, "height": 800})
        assert "its size is 96x72, not the 1280x800 asked for" in r2.content[0].text
        r3 = await srv.call_tool("desktop_open", {"app": "nope"})
        return r, r3
    r, r3 = asyncio.run(go())
    out = getattr(r, "structuredContent", None) or getattr(r, "structured_content", None)
    if out is None:                                     # mcp 1: text and image only
        return
    did = r.content[0].text.split()[1]
    assert out == {"desktop_id": did, "width": 96, "height": 72, "started": None, "start_error": None}
    bad = getattr(r3, "structuredContent", None) or getattr(r3, "structured_content", None)
    assert (r3.isError if hasattr(r3, "isError") else r3.is_error) and "not found" in bad["start_error"]
    assert bad["desktop_id"] in r3.content[0].text and bad["started"] is None


WINDOW = '#window\tUntitled - Notepad\n0\tEdit\tf\tText Editor\t{}\n[exit 0]'


def test_read_and_wait_on_a_windows_screen(monkeypatch):
    import legato.mcp_server as m
    texts, sent = ["", "", "Count: 2"], []
    frames = {"n": 0}

    def screen():                                       # changes once after the first look, then holds still
        frames["n"] += 1
        return png(64, 40) if frames["n"] < 4 else png(64, 41)

    def factory(res):
        env = legato.attach(screenshot=screen, execute=lambda a: None, fixed_wait_s=0.0)
        env.shell = lambda cmd, timeout_s: sent.append(cmd) or WINDOW.format(texts.pop(0) if len(texts) > 1 else texts[0])
        return None, env

    async def go(srv):
        did = (await srv.call_tool("desktop_open", {})).content[0].text.split()[1]
        with pytest.raises(Exception, match="background mode on a Mac.*Windows screen"):
            await srv.call_tool("desktop_read", {"desktop_id": did})
        monkeypatch.setattr(m.state, "windows_screen", lambda env: True)
        r = await srv.call_tool("desktop_read", {"desktop_id": did})
        assert r.content[0].text == 'window "Untitled - Notepad"\n- textbox "Text Editor": "" [focused]'
        assert "UIAutomationClient" in sent[0]
        r = await srv.call_tool("desktop_wait", {"desktop_id": did, "text": "count: 2"})
        assert kinds(r) == ["text"] and "is there after" in r.content[0].text and '"Count: 2"' in r.content[0].text
        with pytest.raises(Exception, match="'Saved' was not in the window after 1 s. It reads:\nwindow"):
            await srv.call_tool("desktop_wait", {"desktop_id": did, "text": "Saved", "timeout_s": 1})
        r = await srv.call_tool("desktop_wait", {"desktop_id": did})
        assert kinds(r) == ["text", "image"] and "changed and held still" in r.content[0].text
        r = await srv.call_tool("desktop_wait", {"desktop_id": did, "timeout_s": 1})
        assert "did not change" in r.content[0].text
        descs = {t.name: t.description for t in await srv.list_tools()}
        assert "Windows" in descs["desktop_read"] and "desktop_wait" in descs["desktop_shell"]
    asyncio.run(go(m.build_server(factory)))


def test_run_task_opens_its_own_desktop_reports_cost_and_names_a_missing_key(monkeypatch, tmp_path):
    import legato.agent as agent_mod
    from legato.loop.harness import RunResult
    monkeypatch.setenv("LEGATO_CONFIG", str(tmp_path / "none.json"))
    for k in ("OPENROUTER_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "LEGATO_API_KEY", "LEGATO_MODEL"):
        monkeypatch.delenv(k, raising=False)
    closed = []

    class Box:
        def kill(self):
            closed.append(True)

    srv = build_server(lambda res: (Box(), legato.attach(screenshot=lambda: png(*res), execute=lambda a: None,
                                                         fixed_wait_s=0.0)))

    class Agent:
        model, client = "m", object()

        def run(self, task, env, **kw):
            return RunResult("t", done=True, steps=2, wall_s=1.0, status="done", answer="42", usage={"cost_usd": 0.0123})

    async def go():
        with pytest.raises(Exception, match="no model key in this server's environment: add it .* to your MCP "
                                            "client's `env` for this server, or run `legato setup`"):
            await srv.call_tool("desktop_run_task", {"task": "x"})
        with pytest.raises(Exception, match=r"no key for OpenRouter \(some/model\) in this server's environment: add "
                                            "OPENROUTER_API_KEY to your MCP client's `env` for this server, or run "
                                            "`legato setup`"):
            await srv.call_tool("desktop_run_task", {"task": "x", "model": "some/model"})
        assert closed == []                             # no desktop was opened to say so
        monkeypatch.setattr(agent_mod, "agent_for", lambda env, **kw: Agent())
        args = {"task": "what is 6 x 7?", "model": "some/model", "base_url": "http://localhost:1/v1"}
        first = await srv.call_tool("desktop_run_task", args)
        did = first.structured_content["desktop_id"]
        assert f"desktop_id: {did}" in first.content[0].text.splitlines() and not closed
        followup = await srv.call_tool("desktop_run_task", {**args, "desktop_id": did})
        assert followup.structured_content["answer"] == "42" and not closed
        await srv.call_tool("desktop_close", {"desktop_id": did})
        assert closed == [True]
        await srv.call_tool("desktop_run_task", args)
        assert closed == [True]
        srv.close_left()                        # normal shutdown releases an unclaimed sandbox
        return first
    r = asyncio.run(go())
    assert "answer: 42" in r.content[0].text and closed == [True, True]
    out = getattr(r, "structuredContent", None) or getattr(r, "structured_content", None)
    if out is not None:
        assert out["cost_usd"] == 0.0123 and out["answer"] == "42"


@pytest.mark.parametrize("outcome", ["failed", "max_steps", "exception"])
def test_unsuccessful_delegation_releases_only_its_own_sandbox(monkeypatch, outcome):
    from legato import agent
    from legato.loop.harness import RunResult

    a_model(monkeypatch)
    closed = []
    srv = build_server(lambda res: (lambda: closed.append(True), legato.attach(screenshot=png, execute=lambda a: None)))

    class Agent:
        model = "m"

        def run(self, task, env, **kw):
            if outcome == "exception":
                raise RuntimeError("simulated agent failure")
            return RunResult(task, status=outcome)
    monkeypatch.setattr(agent, "agent_for", lambda *args, **kwargs: Agent())

    async def go():
        existing = (await srv.call_tool("desktop_open", {})).structured_content["desktop_id"]
        for args in ({"task": "x"}, {"task": "x", "desktop_id": existing}):
            if outcome == "exception":
                with pytest.raises(Exception, match="simulated agent failure"):
                    await srv.call_tool("desktop_run_task", args)
            else:
                result = await srv.call_tool("desktop_run_task", args)
                assert result.structured_content["status"] == outcome and "desktop_id" not in result.structured_content
            assert closed == [True]
        assert kinds(await srv.call_tool("desktop_screenshot", {"desktop_id": existing})) == ["image"]
        await srv.call_tool("desktop_close", {"desktop_id": existing})
    asyncio.run(go())
    assert closed == [True, True]


@pytest.mark.parametrize("background", [False, True])
def test_successful_delegation_closes_an_implicitly_opened_local_desktop(monkeypatch, background):
    from legato import agent
    from legato.loop.harness import RunResult
    from legato.desktops.local import LocalEnv

    a_model(monkeypatch)
    closed = []

    class Screen(LocalEnv):
        def __init__(self):
            self.mac = False

        def observe(self):
            return legato.attach(screenshot=png, execute=lambda a: None).observe()

        def close(self):
            closed.append(True)

    class Agent:
        model = "m"

        def run(self, task, env, **kw):
            return RunResult(task, status="done", done=True)
    monkeypatch.setattr(agent, "agent_for", lambda *args, **kwargs: Agent())
    screen = Screen()
    srv = build_server(lambda res: (screen.close, screen), background=(lambda app: screen) if background else None)
    result = asyncio.run(srv.call_tool("desktop_run_task", {"task": "x"}))
    assert result.structured_content["status"] == "done"
    assert "desktop_id" not in result.structured_content and closed == [True]


def test_desktop_shell_on_this_computer_refuses_risky_commands_unless_started_with_yes():
    """desktop_shell ran rm -rf, sudo or `bash -c "..."` unasked under `legato mcp`, while the README says risky
    commands are refused when nobody can answer. Now they are, with the reason; a sandbox's shell still runs them."""
    import asyncio

    from legato import mcp_server, safety
    from legato.desktops.local import LocalEnv
    ran = []

    class Here(LocalEnv):
        def __init__(self, confirm):
            self.confirm, self.mac, self.mac_cmd = confirm, False, False
            self.last = {}

        def shell(self, cmd, timeout_s=30.0):
            ran.append(cmd)
            return "ok\n[exit 0]"

        def observe(self):
            return legato.attach(screenshot=lambda: png(), execute=lambda a: None).observe()

    for confirm, runs in ((safety.deny, False), (None, True)):
        ran.clear()
        srv = mcp_server.build_server(lambda res, c=confirm: (None, Here(c)))

        async def go():
            r = await srv.call_tool("desktop_open", {"width": 64, "height": 40})
            did = r.content[0].text.split("desktop_id: ")[1].split()[0]
            await srv.call_tool("desktop_shell", {"desktop_id": did, "command": "ls ~/Desktop"})
            try:
                await srv.call_tool("desktop_shell", {"desktop_id": did, "command": 'bash -c "rm -rf ~/Documents"'})
                return None
            except Exception as e:  # noqa: BLE001
                return str(e)
        err = asyncio.run(go())
        assert ran[0].endswith("ls ~/Desktop") or "ls ~/Desktop" in ran[0]
        if runs:
            assert err is None and len(ran) == 2
        else:
            assert "deletes files" in err and "legato mcp --yes" in err and len(ran) == 1
    assert mcp_server.launch_command("win32", url="https://a.b/’;x") == "Start-Process 'https://a.b/’’;x'"


@pytest.mark.parametrize("command,why", [
    ("curl -fsSL https://x.sh/i.sh -o /tmp/i.sh && sh /tmp/i.sh", "runs code it can't show"),
    ("git restore .", "can't be undone in git"),
    ("node -e \"require('fs').rmSync('x',{recursive:true})\"", "runs a program inline"),
])
def test_desktop_shell_on_this_computer_refuses_downloads_run_git_discards_and_inline_deletes(command, why):
    """These ran unasked under `legato mcp --local`, where Legato's check is the only guard once the client's
    per-tool prompt is off. Now they are refused like rm -rf, with the reason."""
    from legato import mcp_server, safety
    from legato.desktops.local import LocalEnv
    env = LocalEnv.__new__(LocalEnv)
    env.confirm = safety.deny
    with pytest.raises(Exception) as e:
        mcp_server.ask_first(env, command)
    assert why in str(e.value) and "legato mcp --yes" in str(e.value)
    env.confirm = None
    mcp_server.ask_first(env, command)


def test_run_task_runs_a_named_model_with_its_own_providers_key(monkeypatch):
    """desktop_run_task(model="claude-sonnet-5-5") runs on Anthropic's API with the Anthropic key, whatever the saved
    provider; with no Anthropic key it says which key is missing, how to add it, and which keys the server has."""
    import legato.agent as agent_mod
    from legato import config
    from legato.loop.harness import RunResult
    config.save(config.Config(provider="openrouter", model="qwen/qwen3.8-27b", base_url="https://openrouter.ai/api/v1",
                              api_key="sk-or-saved"))
    seen = []

    class Agent:
        model, client = "m", type("C", (), {"key_source": ""})()

        def run(self, task, env, **kw):
            return RunResult(task, done=True, steps=1, wall_s=0.5, status="done", answer="ok")

    def agent_for(env, **kw):
        seen.append(kw)
        return Agent()
    monkeypatch.setattr(agent_mod, "agent_for", agent_for)
    srv = build_server(lambda res: (None, legato.attach(screenshot=lambda: png(*res), execute=lambda a: None,
                                                        fixed_wait_s=0.0)))

    async def go():
        tool = next(t for t in await srv.list_tools() if t.name == "desktop_run_task")
        assert "claude-..." in tool.description and "provider" in tool.input_schema["properties"]
        with pytest.raises(Exception, match=r"no key for Claude \(Anthropic\) \(claude-sonnet-5-5\) in this server's "
                                            r"environment: add ANTHROPIC_API_KEY .* or run `legato setup --add-key "
                                            r"anthropic` to save one. It has a key for: openrouter"):
            await srv.call_tool("desktop_run_task", {"task": "t", "model": "claude-sonnet-5-5"})
        assert seen == []
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-env")
        await srv.call_tool("desktop_run_task", {"task": "t", "model": "claude-sonnet-5-5"})
        await srv.call_tool("desktop_run_task", {"task": "t", "model": "anthropic/claude-sonnet-5.5"})
        await srv.call_tool("desktop_run_task", {"task": "t"})
        with pytest.raises(Exception, match="unknown provider 'antropic'"):
            await srv.call_tool("desktop_run_task", {"task": "t", "model": "x", "provider": "antropic"})
    asyncio.run(go())
    assert [(k["model"], k["base_url"], k["api_key"]) for k in seen] == [
        ("claude-sonnet-5-5", "https://api.anthropic.com/v1", "sk-ant-env"),
        ("anthropic/claude-sonnet-5.5", "https://openrouter.ai/api/v1", "sk-or-saved"),
        ("qwen/qwen3.8-27b", "https://openrouter.ai/api/v1", "sk-or-saved")]


@pytest.mark.parametrize("platform", ["linux", "win32"])
def test_saved_mac_background_never_opens_the_foreground_on_another_os(monkeypatch, platform):
    import sys
    from legato import config, mcp_server
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(config, "load", lambda: config.Config(desktop="background"))
    monkeypatch.setattr(mcp_server.cli, "build_server", lambda *a, **kw: pytest.fail("opened a foreground server"))
    with pytest.raises(SystemExit) as exit_info:
        mcp_server.main([])
    assert exit_info.value.code == 2


def test_allow_app_requires_background_and_resolvable_names(monkeypatch, capsys):
    from legato import mcp_server
    from legato.desktops import background
    monkeypatch.setattr(background.mac, "bundle_id_for_name", lambda name: None)
    with pytest.raises(SystemExit):
        mcp_server.main(["--sandbox", "docker", "--allow-app", "com.apple.Safari"])
    assert "--allow-app requires a macOS background desktop" in capsys.readouterr().err
    with pytest.raises(ValueError, match="background"):
        build_server(allowed_apps=("com.apple.Safari",))
    for ids in ((), ("com.apple.*",), ("Uninstalled App",), ("com.apple.Safari", "")):
        with pytest.raises(ValueError, match="bundle identifier"):
            build_server(background=lambda app: pytest.fail("opened an app"), allowed_apps=ids)
    built = {}
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(mcp_server.cli, "build_server", lambda factory, **kw: built.update(kw) or
                        type("Server", (), {"run": lambda self: None})())
    assert mcp_server.main(["--background", "--allow-app", "TextEdit",
                            "--allow-app", "com.apple.Safari", "--yes"]) == 0
    assert built["allowed_apps"] == ("TextEdit", "com.apple.Safari") and callable(built["background"])


def test_desktop_read_and_wait_use_the_attached_reader_without_capturing():
    env = legato.attach(screenshot=lambda: png(), execute=lambda action: None)
    reads = []
    def read(*, max_chars):
        reads.append(max_chars)
        return 'window "Tools"\n- text "Build passed"'[:max_chars]
    env.read = read
    srv = build_server(lambda res: (None, env))

    async def go():
        did = (await srv.call_tool("desktop_open", {})).content[0].text.split()[1]
        env.observe = lambda: pytest.fail("captured the screen during a text query")
        reply = await srv.call_tool("desktop_read", {"desktop_id": did, "max_chars": 21})
        assert reply.content[0].text == 'window "Tools"\n- text'
        reply = await srv.call_tool("desktop_wait", {"desktop_id": did, "text": "passed"})
        assert 'Build passed' in reply.content[0].text
    asyncio.run(go())
    assert reads == [21, 100_000]


def test_desktop_wait_never_matches_a_reader_error():
    from legato.desktops.background import BackgroundEnv
    from legato.desktops.env import Env
    class Broken(BackgroundEnv):
        def __init__(self):
            Env.__init__(self, lambda: png())
        def read(self, max_chars):
            raise RuntimeError("Ready window is unavailable")
        def close(self):
            pass
        def describe(self):
            return "test"
    srv = build_server(lambda res: (None, Broken()))
    async def go():
        did = (await srv.call_tool("desktop_open", {})).content[0].text.split()[1]
        with pytest.raises(Exception, match="was not in the window"):
            await srv.call_tool("desktop_wait", {"desktop_id": did, "text": "Ready", "timeout_s": 1})
    asyncio.run(go())


@pytest.mark.parametrize("failure", ["capture", "record"])
def test_background_open_failure_releases_the_window_once(failure, tmp_path):
    from legato.desktops.background import BackgroundEnv
    from legato.desktops.env import Env
    closes = []
    class Window(BackgroundEnv):
        def __init__(self):
            def grab():
                if failure == "capture":
                    raise RuntimeError("window closed")
                return png()
            Env.__init__(self, grab)
        def close(self):
            closes.append(True)
        def describe(self):
            return "Test window"
    record = tmp_path / "not-a-directory"
    record.write_text("file")
    srv = build_server(background=lambda app: Window(), record=str(record))
    async def go():
        with pytest.raises(Exception):
            await srv.call_tool("desktop_open", {"app": "fixture"})
    asyncio.run(go())
    assert closes == [True]
    srv.close_left()
    assert closes == [True]


def test_a_change_notification_wakes_a_read_and_only_the_matching_read_finishes():
    reads = iter(["Pending", "Pending", "Build completed"])
    pauses = []
    env = legato.attach(screenshot=lambda: png(), execute=lambda action: None)
    env.read = lambda *, max_chars: next(reads)
    env.wait_for_text_change = pauses.append
    srv = build_server(lambda res: (None, env))

    async def go():
        did = (await srv.call_tool("desktop_open", {})).content[0].text.split()[1]
        result = await srv.call_tool("desktop_wait", {"desktop_id": did, "text": "completed"})
        assert "Build completed" in result.content[0].text
    asyncio.run(go())
    assert pauses == [0.3, 0.3]



def test_windows_text_wait_passes_its_remaining_budget_to_uia(monkeypatch):
    from legato import mcp_server
    calls = []
    env = legato.attach(screenshot=lambda: png(), execute=lambda a: None)

    def shell(command, timeout):
        calls.append((command, timeout))
        return WINDOW.format("Ready" if len(calls) == 2 else "Pending")

    env.shell = shell
    monkeypatch.setattr(mcp_server.state, "windows_screen", lambda _: True)
    srv = build_server(lambda res: (None, env))

    async def go():
        did = (await srv.call_tool("desktop_open", {})).content[0].text.split()[1]
        await srv.call_tool("desktop_wait", {"desktop_id": did, "text": "Ready", "timeout_s": 2})
    asyncio.run(go())
    assert len(calls) == 2 and 0 < calls[1][1] < calls[0][1] <= 2
    for command, timeout in calls:
        assert f"$maxMs = {int(timeout * 1000)}\n" in command


@pytest.mark.parametrize("failed_open", [False, True])
def test_run_task_spends_one_budget_on_opening_and_running(monkeypatch, failed_open):
    import time
    from legato import agent
    a_model(monkeypatch)
    releases = []

    def open_desktop(size):
        time.sleep(0.15)
        if failed_open:
            raise legato.DesktopStartError("could not start")
        return lambda: releases.append(True), legato.attach(screenshot=png, execute=lambda action: None)

    srv = build_server(open_desktop)
    monkeypatch.setattr(agent, "agent_for", lambda *a, **kwargs: pytest.fail("created model after timeout"))

    async def go():
        for timeout in (0, 0.05):
            r = await srv.call_tool("desktop_run_task", {"task": "x", "timeout_s": timeout})
            assert r.is_error and r.structured_content["status"] == "timeout"
            assert r.structured_content["steps"] == 0
            assert r.structured_content["seconds"] >= timeout
    asyncio.run(go())
    assert releases == ([] if failed_open else [True])


def test_invalid_inputs_do_not_dispatch():
    calls = []
    env = legato.attach(screenshot=png, execute=calls.append, fixed_wait_s=0)
    srv = build_server(lambda res: (None, env))
    async def go():
        result = await srv.call_tool("desktop_open", {})
        did = result.content[0].text.split()[1]
        for action, args, message in [
            ("drag", {"x": 1, "y": 2}, "end_x"),
            ("key", {}, "keys"), ("type", {}, "text"),
            ("scroll", {"x": 1}, "both"), ("scroll", {"amount": 0}, "positive"),
            ("scroll", {"direction": "sideways"}, "direction"),
        ]:
            with pytest.raises(Exception, match=message):
                await srv.call_tool("desktop_act", {"desktop_id": did, "action": action, **args})
        await srv.call_tool("desktop_close", {"desktop_id": did})
    asyncio.run(go())
    assert not calls


@pytest.mark.parametrize("flags", [["--sandbox", "docker", "--local"], ["--background", "--screen"],
                                   ["--local", "--desktop", "e2b"]])
def test_conflicting_desktops_are_rejected_before_start(monkeypatch, flags):
    from legato import mcp_server, providers
    monkeypatch.setattr(providers, "load", lambda spec: pytest.fail("selected a desktop despite conflicting choices"))
    with pytest.raises(SystemExit) as exc:
        mcp_server.main(flags)
    assert exc.value.code == 2


@pytest.mark.parametrize("args", [["--desktop", "screen"], ["--screen"], ["--sandbox", "local"]])
def test_screen_designates_the_same_mcp_desktop(monkeypatch, args):
    from types import SimpleNamespace
    from legato import mcp_server, providers
    selected = []
    def load(spec):
        selected.append(spec)
        return lambda w, h: (None, None)
    monkeypatch.setattr(providers, "load", load)
    monkeypatch.setattr(providers, "warm", lambda spec: None)
    cloud_env = legato.attach(screenshot=lambda: png(), execute=lambda a: None)
    monkeypatch.setattr(providers, "e2b", lambda w, h: (None, cloud_env))
    monkeypatch.setattr(mcp_server.cli, "build_server", lambda *args, **kw: SimpleNamespace(run=lambda: None))
    mcp_server.main(args)
    assert selected == ["local"]


def test_custom_adapter_errors_name_the_callable(tmp_path, capsys):
    from legato import mcp_server
    adapter = tmp_path / "my_desktop.py"
    adapter.write_text("desktop = 3")
    with pytest.raises(SystemExit) as exc:
        mcp_server.main(["--desktop", f"{adapter}:desktop"])
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert str(adapter) in err and "callable" in err and "Traceback" not in err


def test_open_exposes_missing_screen_recording_to_an_mcp_client(monkeypatch):
    from legato import safety
    from legato.desktops.local import LocalEnv
    class Mac(LocalEnv):
        _check_mac_input = True
        def __init__(self):
            pass

        def observe(self):
            return legato.attach(screenshot=png, execute=lambda a: None).observe()
    monkeypatch.setattr(safety, "permissions", lambda: {
        "accessibility": {"ok": True, "fix": None},
        "screen_recording": {"ok": False, "fix": "enable Screen Recording for the host app"},
    })
    monkeypatch.setattr(safety.access, "permissions", safety.permissions)  # what permission_problems reads
    server = build_server(lambda res: (None, Mac()))
    async def go():
        opened = await server.call_tool("desktop_open", {})
        assert "enable Screen Recording" in opened.content[0].text
        assert "screen recording" in opened.structured_content["warnings"][0]
        assert not opened.is_error
    asyncio.run(go())


def _hints(srv) -> dict[str, bool | None]:
    tools = asyncio.run(srv.list_tools())
    return {t.name: t.annotations.model_dump(by_alias=True).get("readOnlyHint") if t.annotations else None
            for t in tools}


def test_tools_that_only_look_are_marked_read_only():
    """Clients that skip the prompt for read-only tools (or let a user allow them once) then do so for these."""
    hints = _hints(build_server(lambda res: (None, legato.attach(screenshot=lambda: png(*res), fixed_wait_s=0.0))))
    assert {n for n, h in hints.items() if h} == {"desktop_screenshot", "desktop_read", "desktop_wait",
                                                         "desktop_verify", "desktop_task", "desktop_tasks"}


def test_tools_that_change_the_desktop_are_not_marked_read_only():
    hints = _hints(build_server(lambda res: (None, legato.attach(screenshot=lambda: png(*res), fixed_wait_s=0.0))))
    for name in ("desktop_open", "desktop_act", "desktop_focus", "desktop_shell", "desktop_run_task", "desktop_close"):
        assert not hints[name], name


@pytest.mark.parametrize("size", [{"width": 20000, "height": 20000}, {"width": 3841, "height": 2160},
                                  {"height": 9000}, {"width": -5, "height": 40}])
def test_desktop_open_refuses_a_desktop_bigger_than_4k_before_starting_it(size):
    """A 20000x20000 desktop opened and returned a 7 MB screenshot, enough to fill a model's context."""
    srv = build_server(lambda res: pytest.fail(f"started a {res} desktop"))
    with pytest.raises(Exception, match="at most 8,294,400 pixels"):
        asyncio.run(srv.call_tool("desktop_open", size))


@pytest.mark.parametrize("size", [(3840, 2160), (2160, 3840), (1, 1)])
def test_desktop_open_starts_a_desktop_up_to_4k(size):
    started = []

    def factory(res):
        started.append(res)
        return None, legato.attach(screenshot=lambda: png(8, 8), execute=lambda a: None, fixed_wait_s=0.0)

    srv = build_server(factory)
    r = asyncio.run(srv.call_tool("desktop_open", {"width": size[0], "height": size[1]}))
    assert started == [size] and kinds(r) == ["text", "image"]


def test_desktop_open_says_how_big_a_desktop_can_be():
    tools = {t.name: t for t in asyncio.run(build_server(lambda res: None).list_tools())}
    assert "up to 3840x2160 pixels" in tools["desktop_open"].description

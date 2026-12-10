"""Bring your own sandbox: attach(shell=run) on a real X display, and the --sandbox loader."""
import asyncio
import json
import os
import shutil
import subprocess
import time

import pytest

import legato
from legato import providers
from legato.actions import Action
from legato.desktops.env import Env, png_size


@pytest.mark.skipif(not all(shutil.which(b) for b in ("Xvfb", "xdotool", "scrot")), reason="needs Xvfb, xdotool, scrot")
def test_shell_sandbox_on_a_real_display(tmp_path):
    disp = ":96"
    x = subprocess.Popen(["Xvfb", disp, "-screen", "0", "800x600x24"], stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
    try:
        time.sleep(1.0)
        calls = []

        def run(cmd):      # stands in for docker exec, ssh, or a sandbox SDK's run-command call
            calls.append(cmd)
            return subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=30,
                                  env={**os.environ, "DISPLAY": disp, "HOME": str(tmp_path)}).stdout

        env = legato.attach(shell=run, blink_off=False)
        assert png_size(env.observe().screenshot) == (800, 600)
        n = len(calls)
        obs = env.act(Action("click", x=100, y=100))
        assert len(calls) == n + 1                      # one call per action: act, wait, screenshot
        assert png_size(obs.screenshot) == (800, 600) and env.last["helper"]
    finally:
        x.terminate()


def _docker_image():
    import os
    img = os.environ.get("LEGATO_TEST_DOCKER_IMAGE", "")
    if not img or not shutil.which("docker"):
        return None
    ok = subprocess.run(["docker", "image", "inspect", img], capture_output=True).returncode == 0
    return img if ok else None


@pytest.mark.skipif(_docker_image() is None, reason="set LEGATO_TEST_DOCKER_IMAGE to a built desktop image")
def test_docker_sandbox():
    stop, env = providers.load("docker:" + _docker_image())(800, 600)
    try:
        assert png_size(env.observe().screenshot) == (800, 600)
        assert png_size(env.act(Action("click", x=10, y=10)).screenshot) == (800, 600)
        assert env.focus_window("xterm").startswith("focused ")
        assert env.focus_window("no such window").startswith("not found: no such window; open windows: ")
    finally:
        providers.close(stop)


@pytest.mark.skipif(_docker_image() is None, reason="set LEGATO_TEST_DOCKER_IMAGE to a built desktop image")
def test_delegated_docker_export_is_available_until_close(monkeypatch, tmp_path):
    from legato.mcp_server import build_server
    from legato.rl.policy import PolicyClient

    # Only the model is scripted. Input goes through X into the desktop image's startup terminal.
    turns = iter([
        [{"action": "left_click", "coordinate": [120, 120]},
         {"action": "type", "text": "echo exported > /tmp/report.txt"},
         {"action": "key", "keys": "Return"}],
        [{"action": "done", "text": "Saved the report."}],
    ])

    def chat(self, messages, **kwargs):
        calls = [{"type": "function", "function": {"name": "computer", "arguments": json.dumps(action)}}
                 for action in next(turns)]
        return {"content": "", "tool_calls": calls, "usage": {}, "s": 0.01}

    monkeypatch.setattr(PolicyClient, "chat", chat)
    monkeypatch.setenv("LEGATO_CONFIG", str(tmp_path / "settings.json"))
    monkeypatch.setenv("LEGATO_MODEL", "test")
    monkeypatch.setenv("LEGATO_BASE_URL", "http://localhost:1/v1")
    factory = providers.load("docker:" + _docker_image())
    server = build_server(lambda resolution: factory(*resolution))

    async def export():
        result = await server.call_tool("desktop_run_task", {"task": "Export a report in the terminal."})
        assert result.structured_content["status"] == "done", result.content[0].text
        did = result.structured_content["desktop_id"]
        read = await server.call_tool("desktop_shell", {"desktop_id": did, "command": "cat /tmp/report.txt && hostname"})
        data, container_id, status = read.content[0].text.splitlines()
        assert data == "exported" and status == "[exit 0]"
        assert subprocess.run(["docker", "container", "inspect", container_id], capture_output=True).returncode == 0
        await server.call_tool("desktop_close", {"desktop_id": did})
        assert subprocess.run(["docker", "container", "inspect", container_id], capture_output=True).returncode != 0

    try:
        asyncio.run(export())
    finally:
        server.close_left()


def test_sandbox_loader(tmp_path):
    f = tmp_path / "my_desktop.py"
    f.write_text(
        "import legato, pathlib\n"
        "class Box:\n"
        f"    def kill(self): pathlib.Path({str(tmp_path / 'killed')!r}).write_text('yes')\n"
        "def desktop(width, height):\n"
        "    return Box(), legato.attach(screenshot=lambda: b'', execute=lambda a: None)\n"
        "def bare(width, height):\n"
        "    return legato.attach(screenshot=lambda: b'', execute=lambda a: None)\n")
    handle, env = providers.load(f"{f}:desktop")(640, 480)
    assert isinstance(env, Env)
    providers.close(handle)
    assert (tmp_path / "killed").read_text() == "yes"
    handle, env = providers.load(f"{f}:bare")(640, 480)
    assert handle is None and isinstance(env, Env)
    called = []
    providers.close(lambda: called.append(True))
    assert called == [True]
    assert providers.load("e2b") is providers.e2b and providers.load("local") is providers.local
    assert providers.load("docker") is providers.docker
    with pytest.raises(ValueError):
        providers.load("not-a-spec")


def test_doctor_json(capsys, monkeypatch):
    import json
    from legato.cli import doctor
    from legato.cli.doctor import main
    monkeypatch.setattr(doctor, "window_capture", lambda app, perms: {"ok": None, "state": "not checked", "fix": None})
    assert main(["--json"]) == 0
    d = json.loads(capsys.readouterr().out)
    assert {"docker", "local", "e2b"} <= set(d["sandboxes"]) and "mcp" in d and d["legato"] == legato.__version__


def test_e2b_uses_the_saved_key_and_says_how_to_save_one(monkeypatch, own_config):
    import sys
    from types import SimpleNamespace

    from legato import config
    created = []
    monkeypatch.setitem(sys.modules, "e2b_desktop", SimpleNamespace(Sandbox=SimpleNamespace(
        create=lambda **kw: created.append(kw) or pytest.fail("E2B was called without a key"))))
    with pytest.raises(legato.DesktopStartError, match="legato setup --cloud"):
        providers.e2b(800, 600)
    assert created == []
    config.save(config.Config(e2b_api_key="e2b-saved"))
    monkeypatch.setattr(providers, "attach", lambda sb: "env")
    sandbox = object()
    monkeypatch.setitem(sys.modules, "e2b_desktop", SimpleNamespace(Sandbox=SimpleNamespace(
        create=lambda **kw: created.append(kw) or sandbox)))
    assert providers.e2b(800, 600) == (sandbox, "env")
    monkeypatch.setenv("E2B_API_KEY", "e2b-env")
    providers.e2b(800, 600)
    assert [kw["api_key"] for kw in created] == ["e2b-saved", "e2b-env"]

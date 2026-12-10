"""Exercise transport, guest gates and foreground ownership without controlling a display."""
import argparse
import asyncio
import os
from pathlib import Path
import shlex
import subprocess
import sys
from types import SimpleNamespace

import pytest

import legato
from legato import mac_vm, mcp_server

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp_server"))   # also when this file runs as the guest
from test_mcp import png  # noqa: E402


def opened_text(result) -> str:
    # MCP 2.x returns CallToolResult, 1.x returns content or (content, structured content).
    if hasattr(result, "model_dump"):
        return result.model_dump(by_alias=True)["content"][0]["text"]
    content = result[0] if isinstance(result, tuple) else result
    return content[0].text


@pytest.mark.parametrize("alias", ["", "-Jproxy", "someone@vm", "host;id", "vm\n--flag"])
def test_alias_must_be_one_host_name(alias):
    with pytest.raises(ValueError, match="SSH host alias"):
        mac_vm.ssh_command(alias, "true")


def test_mcp_vm_runs_only_ssh_and_carries_screen_options(monkeypatch):
    captured = []
    monkeypatch.setattr(os, "execvp", lambda program, argv: captured.append((program, argv)))
    monkeypatch.setenv("LEGATO_DESKTOP", "screen")
    record = "VM frames 'quoted' $(untouched)"
    mcp_server.main(["--mac-vm", "agents.vm-1", "--image-format", "png", "--fixed-wait", "0",
                     "--wait-scope", "app", "--record", record, "--max-requests-per-task", "3", "--max-tasks", "2",
                     "--yes"])
    [(program, args)] = captured
    assert program == "ssh"
    assert set(("-T", "-a", "-x", "BatchMode=yes", "StrictHostKeyChecking=yes", "ClearAllForwardings=yes",
                "ControlPath=none")) <= set(args)
    assert args[-3:-1] == ["--", "agents.vm-1"]
    remote = shlex.split(args[-1])
    assert remote == ["exec", "$HOME/.legato-vm/bin/python", "-I", "-m", "legato.mac_vm", "--serve",
                      "--image-format", "png", "--wait-scope", "app", f"--record={record}",
                      "--fixed-wait", "0.0", "--max-requests-per-task", "3", "--max-tasks", "2", "--yes"]


def test_mcp_vm_cannot_select_another_backend_or_fall_back(monkeypatch, capsys):
    def fail(*args):
        raise FileNotFoundError("ssh missing")
    monkeypatch.setattr(os, "execvp", fail)
    with pytest.raises(SystemExit) as conflict:
        mcp_server.main(["--mac-vm", "worker", "--screen"])
    assert conflict.value.code == 2 and "not allowed" in capsys.readouterr().err
    with pytest.raises(SystemExit) as apps:
        mcp_server.main(["--mac-vm", "worker", "--allow-app", "Safari"])
    assert apps.value.code == 2 and "background desktop" in capsys.readouterr().err
    with pytest.raises(SystemExit) as cloud:
        mcp_server.main(["--mac-vm", "worker", "--cloud", "docker"])
    assert cloud.value.code == 2 and "--cloud does not reach" in capsys.readouterr().err
    with pytest.raises(SystemExit) as missing:
        mcp_server.main(["--mac-vm", "worker"])
    assert missing.value.code == 2 and "ssh missing" in capsys.readouterr().err


def test_guest_refuses_physical_mac_before_checking_console(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(mac_vm.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: SimpleNamespace(stdout="Mac15,3\n"))
    monkeypatch.setattr(mac_vm, "verify_console", lambda: pytest.fail("read the physical Mac console"))
    with pytest.raises(RuntimeError, match="must identify a VirtualMac guest"):
        mac_vm.verify_guest()


@pytest.mark.parametrize("key,value", [("screen_recording", None), ("accessibility", False)])
def test_guest_requires_affirmative_permissions(monkeypatch, key, value):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(mac_vm.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: SimpleNamespace(stdout="VirtualMac2,1\n"))
    monkeypatch.setattr(mac_vm, "verify_console", lambda: None)
    perms = {"screen_recording": {"ok": True}, "accessibility": {"ok": True}}
    monkeypatch.setattr(mac_vm.safety, "permissions", lambda: perms)
    monkeypatch.setattr(mac_vm.safety.access, "permissions", mac_vm.safety.permissions)  # what permission_problems reads
    assert mac_vm.verify_guest() is None
    perms[key]["ok"] = value
    with pytest.raises(RuntimeError, match="cannot verify"):
        mac_vm.verify_guest()


@pytest.mark.parametrize("uid,console_uid,updates", [
    (0, 0, {}), (501, 502, {}), (501, 501, {"uid": 502}), (501, 501, {"console": False}),
    (501, 501, {"login": False}), (501, 501, {"CGSSessionScreenIsLocked": True}),
])
def test_guest_requires_its_own_unlocked_console(monkeypatch, uid, console_uid, updates):
    session = {"uid": uid, "console": True, "login": True, **updates}
    quartz = SimpleNamespace(CGSessionCopyCurrentDictionary=lambda: session, kCGSessionUserIDKey="uid",
                             kCGSessionOnConsoleKey="console", kCGSessionLoginDoneKey="login")
    monkeypatch.setitem(sys.modules, "Quartz", quartz)
    monkeypatch.setattr(os, "getuid", lambda: uid, raising=False)
    orig = os.stat
    monkeypatch.setattr(os, "stat", lambda path, *a, **kw:
                        SimpleNamespace(st_uid=console_uid) if path == "/dev/console" else orig(path, *a, **kw))
    with pytest.raises(RuntimeError, match="unlocked graphical login"):
        mac_vm.verify_console()


def test_check_only_reads_guest_prerequisites(monkeypatch, capsys):
    monkeypatch.setattr(mac_vm, "serve", lambda *args: pytest.fail("--check tried to claim the foreground"))
    monkeypatch.setattr(mac_vm, "verify_guest", lambda: None)
    assert mac_vm.main(["--check"]) == 0 and "Ready:" in capsys.readouterr().out
    def unready():
        raise RuntimeError("screen unavailable")
    monkeypatch.setattr(mac_vm, "verify_guest", unready)
    assert mac_vm.main(["--check"]) == 1
    captured = capsys.readouterr()
    assert not captured.out and "screen unavailable" in captured.err


@pytest.mark.skipif(sys.platform == "win32", reason="the foreground lock is on the macOS guest")
def test_vm_foreground_claim_contention_and_process_exit(tmp_path):
    # A different process holds the kernel lock. Terminating it releases the lock without removing the inode.
    path = tmp_path / "foreground.lock"
    script = ("import sys; from pathlib import Path; from legato.mac_vm import foreground_claim\n"
              "with foreground_claim(Path(sys.argv[1])):\n print('ready', flush=True); input()")
    with subprocess.Popen([sys.executable, "-c", script, str(path)], cwd=Path(legato.__file__).parent.parent,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as proc:
        try:
            assert proc.stdout.readline() == "ready\n"
            with pytest.raises(RuntimeError, match="another Legato MCP client"):
                with mac_vm.foreground_claim(path):
                    pytest.fail("duplicate claim")
        finally:
            proc.terminate()
    with mac_vm.foreground_claim(path):
        assert path.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="the foreground lock is on the macOS guest")
def test_one_open_screen_per_session_and_cleanup_after_failed_open(monkeypatch, tmp_path):
    # Run the real MCP tools with only the guest's screen hardware replaced.
    events = []
    def screen(**kwargs):
        assert kwargs["confirm"] is mac_vm.safety.deny
        n = len(events)
        events.append("opened")
        def shot():
            if n == 0:
                raise RuntimeError("sample capture failure")
            return png()
        env = legato.attach(screenshot=shot, execute=lambda a: None)
        env.close = lambda: events.append("closed")
        return env

    path = tmp_path / "lock"
    original = mcp_server.build_server
    def build(*args, **kwargs):
        server = original(*args, **kwargs)
        async def run():
            names = {tool.name for tool in await server.list_tools()}
            assert "desktop_act" in names and "desktop_open_window" not in names and "desktop_list_seats" not in names
            with pytest.raises(Exception, match="sample capture failure"):
                await server.call_tool("desktop_open", {})
            result = await server.call_tool("desktop_open", {})
            did = opened_text(result).split()[1]
            with pytest.raises(Exception, match="one foreground desktop"):
                await server.call_tool("desktop_open", {})
            await server.call_tool("desktop_close", {"desktop_id": did})
            with pytest.raises(RuntimeError, match="another Legato MCP client"):
                with mac_vm.foreground_claim(path):
                    pytest.fail("session lost its lock on desktop_close")
            await server.call_tool("desktop_open", {})
        server.run = lambda: asyncio.run(run())
        return server

    monkeypatch.setattr(mcp_server, "build_server", build)
    monkeypatch.setattr(mac_vm, "GuestScreen", screen)
    monkeypatch.setattr(mac_vm, "verify_console", lambda: None)
    opts = argparse.Namespace(record=None, image_format="png", wait_scope="screen", fixed_wait=0, yes=False,
                              max_requests_per_task=None, max_tasks=5)
    mac_vm.serve(opts, path)
    assert events == ["opened", "closed"] * 3


@pytest.mark.skipif(sys.platform == "win32", reason="simulate a Unix SSH host")
def test_vm_transport_real_stdio_and_disconnect(tmp_path):
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    # The test SSH forwards the command to this file's guest fixture instead of acquiring a real VM.
    ssh = tmp_path / "ssh"
    ssh.write_text(f"""#!{sys.executable}
import os, shlex, sys
assert sys.argv[-2] == "fixture"
words = shlex.split(sys.argv[-1])
assert words[:6] == ["exec", "$HOME/.legato-vm/bin/python", "-I", "-m", "legato.mac_vm", "--serve"]
os.execv(sys.executable, [sys.executable, {str(Path(__file__).resolve())!r}, *words[5:]])
""")
    ssh.chmod(0o700)
    events = tmp_path / "events"
    project = str(Path(legato.__file__).parent.parent)
    params = StdioServerParameters(command=sys.executable, args=["-m", "legato", "mcp", "--mac-vm", "fixture"],
                                   cwd=project, env={"PATH": str(tmp_path) + os.pathsep + os.defpath,
                                                     "PYTHONPATH": project, "TEST_VM_EVENTS": str(events)})
    async def run():
        async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as session:
            hello = await session.initialize()
            assert "persistent macOS VM" in hello.instructions
            opened = await session.call_tool("desktop_open", {})
            payload = opened.model_dump(by_alias=True)
            assert not payload["isError"]
            did = payload["content"][0]["text"].split()[1]
            drag = await session.call_tool("desktop_act", {"desktop_id": did, "action": "drag", "x": 2, "y": 2,
                                                           "end_x": 4, "end_y": 5})
            assert not drag.model_dump(by_alias=True)["isError"]
        assert events.read_text().splitlines() == ["drag", "closed"]
    asyncio.run(asyncio.wait_for(run(), 15))


if __name__ == "__main__":
    from unittest.mock import patch

    events = Path(os.environ["TEST_VM_EVENTS"])
    def record(event):
        with events.open("a") as log:
            print(event, file=log)

    def screen(**kwargs):
        env = legato.attach(screenshot=png, execute=lambda action: record(action.type), fixed_wait_s=0)
        env.close = lambda: record("closed")
        return env

    serve = mac_vm.serve
    with (patch.object(mac_vm, "verify_guest"), patch.object(mac_vm, "verify_console"),
          patch.object(mac_vm, "GuestScreen", screen),
          patch.object(mac_vm, "serve", lambda options, _: serve(options, events.parent / "lock"))):
        raise SystemExit(mac_vm.main())

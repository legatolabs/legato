"""One name for where an agent works, in every command and in Python, and desktops that say what they can do."""
from __future__ import annotations

import asyncio
import struct
import sys
import zlib
from pathlib import Path
from types import SimpleNamespace

import pytest

import legato
from legato import agent as ag
from legato import config, desktops, mcp_server, setup
from legato.__main__ import main
from legato.background import BACKGROUND, BackgroundEnv
from legato.env import LINUX_SANDBOX, Capabilities, ShellEnv
from legato.local import LocalEnv, screen_capabilities

DOCS = Path(__file__).resolve().parents[1] / "docs"


def png(w=64, h=40):
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xffffffff)
    raw = b"".join(b"\x00" + b"\x10\x20\x30" * w for _ in range(h))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


# ------------------------------------------------------------ one name

def test_a_desktop_has_one_name_and_an_app_is_part_of_it():
    assert config.where("screen") == ("screen", None) and config.where("local") == ("screen", None)
    assert config.where("app") == ("background", None) and config.where("background") == ("background", None)
    assert config.where("app:Notes") == ("background", "Notes")
    assert config.where(" app: Google Chrome ") == ("background", "Google Chrome")
    assert config.where("vm") == ("vm", None) and config.where("vm:legato-2") == ("vm:legato-2", None)
    assert config.where("docker:my/image") == ("docker:my/image", None) and config.where("e2b") == ("e2b", None)
    with pytest.raises(ValueError, match="app: needs an app's name"):
        config.where("app:")
    with pytest.raises(ValueError):
        config.where("nonsense")
    for name in ("screen", "app:NAME", "vm:NAME", "docker:IMAGE", "e2b", "path/to/file.py:function"):
        assert name in config.WHERE                 # the one sentence every command's --help shows


def test_python_takes_the_same_name(monkeypatch):
    opened = []

    def background(name, **kw):
        opened.append(name)
        return SimpleNamespace(close=lambda: None, describe=lambda: f"{name}'s window")
    monkeypatch.setattr(ag.sys, "platform", "darwin")
    monkeypatch.setattr("legato.background.background", background)
    env, close, what = ag.open_desktop("app:Notes", cfg=config.Config())
    assert opened == ["Notes"] and what == "Notes's window, in the background"
    ag.open_desktop("app", task="In Reminders, add milk", cfg=config.Config(app="Mail"))
    assert opened[-1] == "Mail"                     # `app` alone: the saved app (else the one the task names)


def test_legato_run_takes_it_and_the_short_flags_mean_the_same(monkeypatch, capsys):
    seen = []

    def open_desktop(desktop, **kw):
        seen.append((desktop, kw.get("app")))
        raise RuntimeError("stop here")
    monkeypatch.setattr(ag, "open_desktop", open_desktop)
    base = ["run", "a task", "--model", "m", "--base-url", "http://localhost:8000/v1"]
    for flags in (["--desktop", "app:Notes"], ["--app", "Notes"], ["--sandbox", "app:Notes"]):
        assert main(base + flags) == 2
    assert seen == [("background", "Notes")] * 3
    assert "cannot start Notes's window" in capsys.readouterr().err
    assert main(base + ["--desktop", "vm:legato-2"]) == 2 and seen[-1] == ("vm:legato-2", None)
    assert main(base + ["--desktop", "screen"]) == 2 and main(base + ["--screen"]) == 2
    assert seen[-2:] == [("screen", None)] * 2
    assert main(base + ["--desktop", "app:"]) == 2 and "app: needs an app's name" in capsys.readouterr().err
    with pytest.raises(SystemExit):                 # the flag this replaced before it shipped
        main(base + ["--vm"])


def test_setup_saves_it(tmp_path, monkeypatch):
    monkeypatch.setenv("LEGATO_CONFIG", str(tmp_path / "config.json"))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.setattr(setup, "coding_agents", lambda: [])
    monkeypatch.setattr(setup, "permission_lines", lambda request=False: [])
    monkeypatch.setattr(sys, "platform", "darwin")
    assert setup.main(["--desktop", "app:Notes"]) in (0, None)
    cfg = config.load(use_env=False)
    assert (cfg.desktop, cfg.app) == ("background", "Notes")
    assert setup.main(["--desktop", "vm"]) in (0, None) and config.load(use_env=False).desktop == "vm"


def test_the_mcp_server_takes_it(monkeypatch):
    built = []

    def build_server(factory, **kw):
        built.append(kw)
        raise SystemExit(0)
    monkeypatch.setattr(mcp_server, "build_server", build_server)
    monkeypatch.setattr(sys, "platform", "darwin")
    with pytest.raises(SystemExit):
        mcp_server.main(["--desktop", "app:Safari"])
    assert built[-1]["background"] is not None and built[-1]["background_app"] == "Safari"
    with pytest.raises(SystemExit):
        mcp_server.main(["--background"])
    assert built[-1]["background"] is not None and built[-1]["background_app"] is None
    with pytest.raises(SystemExit):
        mcp_server.main(["--desktop", "screen"])
    assert built[-1]["background"] is None


# ------------------------------------------------------------ what a desktop can do

def test_each_desktop_says_what_it_can_do():
    assert screen_capabilities("darwin") == Capabilities(os="macos", shell="bash", applescript=True, own_input=False)
    assert screen_capabilities("win32").shell == "powershell" and not screen_capabilities("win32").applescript
    assert screen_capabilities("linux").os == "linux"
    assert LocalEnv.capabilities(object.__new__(LocalEnv)) == screen_capabilities()
    assert BackgroundEnv.capabilities(object.__new__(BackgroundEnv)) is BACKGROUND
    assert BACKGROUND.cannot() == ["work in more than one app", "drag", "copy and paste", "save, export or print"]
    assert BACKGROUND.own_input and BACKGROUND.read
    assert ShellEnv.capabilities(object.__new__(ShellEnv)) is LINUX_SANDBOX and LINUX_SANDBOX.cannot() == []
    plain = legato.attach(screenshot=png, execute=lambda a: None)
    assert plain.capabilities() == Capabilities()                      # nothing is known of it: no shell given
    mine = legato.attach(screenshot=png, execute=lambda a: None,
                         capabilities=legato.Capabilities(os="windows", shell="powershell", drag=False))
    assert mine.capabilities().os == "windows" and mine.capabilities().cannot() == ["drag"]


def test_the_agent_is_chosen_from_what_the_desktop_can_do():
    def env(**caps):
        return legato.attach(screenshot=png, execute=lambda a: None, capabilities=Capabilities(**caps))
    mac = dict(os="macos", shell="bash", applescript=True)
    assert ag.desktop_kind(env(**mac, own_input=False)) == "mac-screen"
    assert ag.desktop_kind(env(**mac)) == "mac-vm"                     # a Mac desktop of its own, whoever made it
    assert ag.desktop_kind(env(**mac, apps="one")) == "mac-background"
    assert ag.desktop_kind(env(os="macos")) == "other"                # no shell or AppleScript there: the defaults
    assert ag.desktop_kind(env(os="linux", shell="bash")) == "other"
    assert ag.desktop_kind(env(os="windows", shell="powershell", own_input=False)) == "other"
    assert ag.desktop_kind(None) == "other" and ag.desktop_kind(object()) == "other"
    guest = env(**mac)
    guest.shell = lambda cmd, timeout_s=30.0: f"ran {cmd}\n[exit 0]"
    agent = ag.agent_for(guest, model="some/model", base_url="http://localhost:1/v1", api_key="k")
    assert agent.plan_mode and set(agent.tools) == {"bash", "applescript"}
    assert agent.tools["bash"].handler({"command": "echo hi"}).startswith("ran echo hi")   # in that desktop's shell


def test_the_docs_show_the_table_the_code_declares():
    page = (DOCS / "sandboxes.md").read_text()
    for line in desktops.markdown().splitlines():
        assert line in page, f"docs/sandboxes.md is missing this row of `python -m legato.desktops`:\n{line}"
    assert list(desktops.builtin()) == ["screen (macOS)", "screen (Windows)", "screen (Linux)", "app:NAME", "vm",
                                        "docker", "e2b"]


def test_an_mcp_client_is_told_up_front_what_a_desktop_cannot_do():
    def factory(res):
        return None, legato.attach(screenshot=lambda: png(96, 72), execute=lambda a: None, fixed_wait_s=0.0,
                                   capabilities=BACKGROUND)
    srv = mcp_server.build_server(factory)
    r = asyncio.run(srv.call_tool("desktop_open", {}))
    content = r.content if hasattr(r, "content") else r
    text = content[0].text if hasattr(content[0], "text") else str(content[0])
    assert "This desktop cannot: work in more than one app, drag, copy and paste, save, export or print." in text
    out = getattr(r, "structuredContent", None) or getattr(r, "structured_content", None)
    if out is not None:                                # mcp 1 has no structured content
        assert out["capabilities"] == BACKGROUND.to_dict()

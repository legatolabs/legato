"""`legato vm` and `--desktop vm`: macOS guests made with one command, and their screen as a desktop for an agent on the host.

No Mac or VM is needed: Tart and ssh are fakes, and the guest side of the connection is the real
`legato.mac_vm --env` server in a child process with a fake screen."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from legato import config, mac_vm, mcp_server, safety, vm
from legato.actions import Action
from legato.agent import agent_for, desktop_kind, open_desktop
from legato.env import DesktopError, DesktopStartError

# The guest: the real server, on a screen that records what it was asked and behaves like legato.local() where it
# matters here (a risky key asks first, a drag is unavailable, a failure is an exception).
GUEST = r'''
import sys
from pathlib import Path
from legato import mac_vm, safety
from legato.env import Obs

PNG = bytes.fromhex("89504e470d0a1a0a") + bytes(8) + (640).to_bytes(4, "big") + (480).to_bytes(4, "big") + b"pixels"


class Screen:
    def __init__(self, **kw):
        self.kw, self.last, self.confirm = kw, {}, kw.get("confirm")

    def observe(self):
        self.last = {"obs_s": 0.01}
        return Obs(PNG, 640, 480)

    def act(self, a, *, settle=True):
        if a.type == "drag":
            raise safety.Unavailable("this desktop can't drag")
        if a.type == "scroll":
            raise RuntimeError("the screen went away")
        if a.type == "key" and a.keys == "cmd+q" and self.confirm is not None and not self.confirm("press cmd+q"):
            raise safety.Denied("press cmd+q")
        print("noise on stdout")                     # must not reach the protocol
        self.last = {"act_s": 0.02, "settle_s": 0.3, "did": a.describe(), "settle": settle, "wait": self.kw["wait"]}
        return Obs(PNG, 640, 480)

    def close(self):
        pass


mac_vm.GuestScreen = Screen
mac_vm.verify_guest = mac_vm.verify_console = lambda: None
serve_env = mac_vm.serve_env
mac_vm.serve_env = lambda options, _: serve_env(options, Path(sys.argv[1]))
raise SystemExit(mac_vm.main(sys.argv[2:]))
'''


def guest(tmp_path: Path, *flags: str, confirm=None, name: str = "legato-1") -> vm.GuestEnv:
    argv = [sys.executable, "-c", GUEST, str(tmp_path / "lock"), "--env", "--wait", "cells", *flags]
    return vm.GuestEnv(argv, name=name, confirm=confirm)


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("LEGATO_CONFIG", str(tmp_path / "cfg" / "config.json"))
    return tmp_path / "cfg" / "vms"


def test_the_guest_screen_is_a_desktop_actions_screenshots_timings_and_a_shell(tmp_path):
    env = guest(tmp_path)
    try:
        obs = env.observe()
        assert (obs.width, obs.height) == (640, 480) and obs.screenshot.startswith(b"\x89PNG")
        obs = env.act(Action("click", x=10, y=20))
        assert obs.screenshot.endswith(b"pixels")
        assert env.last == {"act_s": 0.02, "settle_s": 0.3, "did": "click (10, 20)", "settle": True, "wait": "cells"}
        env.act(Action("type", text="hi"), settle=False)
        assert env.last["settle"] is False
        assert env.shell("echo from-the-guest").splitlines() == ["from-the-guest", "[exit 0]"]
        assert env.act(Action("done")).width == 640              # an ending is only a look
        assert env.describe() == "the macOS VM legato-1"
    finally:
        env.close()
    assert env._p.poll() == 0                                    # asked to close: the guest's server ended cleanly


def test_what_the_guest_cannot_or_may_not_do_comes_back_as_the_same_exceptions(tmp_path):
    env = guest(tmp_path)
    try:
        with pytest.raises(safety.Unavailable, match="can't drag"):
            env.act(Action("drag", x=1, y=1, x2=5, y2=5))
        with pytest.raises(DesktopError, match="RuntimeError: the screen went away"):
            env.act(Action("scroll", direction="down"))
        env.act(Action("key", keys="cmd+q"))                     # no confirm on the host: nothing is asked
        assert env.last["did"] == "key cmd+q"
    finally:
        env.close()


def test_a_risky_action_in_the_guest_is_asked_about_on_the_host(tmp_path):
    asked, answer = [], [False]
    env = guest(tmp_path, "--ask", confirm=lambda what: asked.append(what) or answer[0])
    try:
        with pytest.raises(safety.Denied, match="press cmd\\+q"):
            env.act(Action("key", keys="cmd+q"))
        answer[0] = True
        env.act(Action("key", keys="cmd+q"))
        assert asked == ["press cmd+q", "press cmd+q"] and env.last["did"] == "key cmd+q"

        def nobody(what):
            raise safety.NeedsYes(f"stopped before a risky action: {what}")
        env.confirm = nobody
        with pytest.raises(safety.NeedsYes):                     # the run ends, and the guest did not press it
            env.act(Action("key", keys="cmd+q"))
        assert env.act(Action("click", x=1, y=1)).width == 640   # the connection is still in step
    finally:
        env.close()


def test_a_guest_holds_one_agent_and_a_free_one_is_found(tmp_path, home, monkeypatch):
    first = guest(tmp_path)
    try:
        with pytest.raises(vm.Busy, match="in use"):
            guest(tmp_path)
        for n in ("legato-1", "legato-2"):
            (home / n).mkdir(parents=True)
            (home / n / "vm.json").write_text(json.dumps({"name": n, "user": "admin"}))
        opened = []

        def fake(argv, **kw):
            opened.append(kw["name"])
            if kw["name"] == "legato-1":
                raise vm.Busy("the VM legato-1 is in use")
            return SimpleNamespace(name=kw["name"])
        monkeypatch.setattr(vm, "GuestEnv", fake)
        tart = SimpleNamespace(ip=lambda name, wait_s=0: "192.168.64.7")
        assert vm.desktop(None, tart=tart).name == "legato-2" and opened == ["legato-1", "legato-2"]
        monkeypatch.setattr(vm, "GuestEnv", lambda argv, **kw: (_ for _ in ()).throw(vm.Busy("in use")))
        with pytest.raises(DesktopStartError, match="every VM is in use \\(legato-1, legato-2\\)"):
            vm.desktop(None, tart=tart)
    finally:
        first.close()


def test_a_guest_that_cannot_start_says_why_in_one_line(tmp_path, home):
    with pytest.raises(DesktopStartError, match="there is no VM yet: `legato vm create`"):
        vm.desktop(None)
    script = "import sys; print('legato mac-vm: cannot verify Screen Recording in the guest', file=sys.stderr); sys.exit(1)"
    with pytest.raises(DesktopStartError, match="cannot use the VM mine: legato mac-vm: cannot verify Screen Recording"
                                                ".*was read as an SSH alias of your own"):
        vm.GuestEnv([sys.executable, "-c", script], name="mine")
    old = "import json; print(json.dumps({'ok': True, 'protocol': 0, 'version': '0.1'}), flush=True); input()"
    with pytest.raises(DesktopStartError, match="another version of Legato \\(0.1\\): `legato vm update mine`"):
        vm.GuestEnv([sys.executable, "-c", old], name="mine")
    with pytest.raises(DesktopStartError, match="cannot start the VM bad name"):
        vm.desktop("bad name")


def test_an_agent_in_a_guest_gets_the_mac_setup_with_its_tools_running_in_the_guest(tmp_path):
    asked = []
    env = guest(tmp_path, "--ask", confirm=lambda what: asked.append(what) or False)
    try:
        assert desktop_kind(env) == "mac-vm"
        agent = agent_for(env, model="some/model", base_url="http://localhost:1/v1", api_key="k")
        assert set(agent.tools) == {"bash", "applescript"} and agent.plan_mode
        ran = []
        shell = env.shell
        env.shell = lambda cmd, timeout_s=30.0: ran.append(cmd) or shell(cmd, timeout_s)
        tools = agent_for(env, model="some/model", base_url="http://localhost:1/v1", api_key="k").tools
        assert tools["bash"].handler({"command": "echo in-the-guest"}).splitlines()[0] == "in-the-guest"
        assert ran == ["echo in-the-guest"]
        assert tools["bash"].handler({"command": "rm -rf ~/Documents"}).startswith("not run: the person said no")
        assert ran == ["echo in-the-guest"] and "rm -rf ~/Documents" in asked[0]     # asked here, never sent there
        tools["applescript"].handler({"script": 'tell application "Notes" to count notes'})
        assert any("osacompile" in cmd for cmd in ran[1:])       # compiled in the guest, not on this computer
    finally:
        env.close()


class FakeTart(vm.Tart):
    def __init__(self, calls):
        self.calls, self.running, self.vms = calls, set(), set()

    def exists(self, name):
        return name in self.vms

    def clone(self, image, name):
        self.calls.append(["tart", "clone", image, name])
        self.vms.add(name)

    def configure(self, name, memory_mb, cpus):
        self.calls.append(["tart", "set", name, str(memory_mb), str(cpus)])

    def ip(self, name, wait_s=0):
        return "192.168.64.9" if name in self.running else None

    def run(self, name, log, show=False):
        self.calls.append(["tart", "run", name, "window" if show else "no window"])
        self.running.add(name)

    def stop(self, name):
        self.calls.append(["tart", "stop", name])
        self.running.discard(name)

    def delete(self, name):
        self.calls.append(["tart", "delete", name])
        self.vms.discard(name)


def fake_sh(calls, fail=None, password_still_works=False):
    """subprocess.run for ssh and ssh-keygen: records each call; `fail(args, kw)` may return a failing result."""
    def sh(args, **kw):
        calls.append(list(args))
        calls[-1].append({k: kw[k] for k in ("input", "env") if kw.get(k)})
        if fail and (out := fail(args, kw)):
            return out
        if args[0] == "ssh-keygen":
            path = Path(args[args.index("-f") + 1])
            path.write_text("PRIVATE")
            Path(str(path) + ".pub").write_text("ssh-ed25519 AAAA legato\n")
        if args[0] == "ssh" and "PubkeyAuthentication=no" in args and args[-1] == "true" and not password_still_works:
            return subprocess.CompletedProcess(args, 255, "", "Permission denied")
        return subprocess.CompletedProcess(args, 0, "Ready", "")
    return sh


def on_a_mac(monkeypatch):
    monkeypatch.setattr(vm.sys, "platform", "darwin")
    monkeypatch.setattr(vm.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(vm.time, "sleep", lambda s: None)


def test_create_makes_a_guest_with_a_key_of_its_own_and_legato_in_it(home, monkeypatch):
    on_a_mac(monkeypatch)
    monkeypatch.setenv("LEGATO_VM_PASSWORD", "s3cret")
    calls, said = [], []
    name = vm.create(tart=FakeTart(calls), sh=fake_sh(calls), say=said.append, package="legatolabs==9.9")
    assert name == "legato-1" and vm.names() == ["legato-1"]
    assert [c[:3] for c in calls[:3]] == [["tart", "clone", vm.IMAGE], ["tart", "set", "legato-1"],
                                         ["tart", "run", "legato-1"]]
    assert calls[2][3] == "no window"
    d = home / "legato-1"
    conf = (d / "ssh_config").read_text()
    assert "HostName 192.168.64.9" in conf and "User admin" in conf and "HostKeyAlias legato-vm-legato-1" in conf
    assert f'UserKnownHostsFile "{d / "known_hosts"}"' in conf and "IdentitiesOnly yes" in conf
    ssh = [c for c in calls if c[0] == "ssh"]
    # the one sign-in by password: the password is in the environment of ssh, never among its arguments
    first = ssh[0]
    assert "PubkeyAuthentication=no" in first and "StrictHostKeyChecking=accept-new" in first
    assert first[-1]["env"]["LEGATO_VM_PASSWORD"] == "s3cret" and first[-1]["input"].startswith("ssh-ed25519")
    assert not any("s3cret" in str(a) for c in calls for a in c[:-1])
    # every later connection: this guest's settings, its key only, and the host key recorded on the first
    install = ssh[1]
    assert install[:3] == ["ssh", "-F", str(d / "ssh_config")] and "StrictHostKeyChecking=yes" in install
    assert "BatchMode=yes" in install and install[-2] == "bash -l -s"
    script = install[-1]["input"]
    assert "pip -q install legatolabs==9.9" in script and "legato.mac_vm --check" in script
    assert "PasswordAuthentication no" in script and "000-legato.conf" in script
    assert vm.info("legato-1")["package"] == "legatolabs==9.9"
    assert not any("still accepts SSH sign-ins by password" in s for s in said) and said[-1].startswith("Ready.")
    assert vm._next_name() == "legato-2"


def test_create_says_when_password_sign_ins_could_not_be_turned_off(home, monkeypatch):
    on_a_mac(monkeypatch)
    calls, said = [], []
    vm.create("work", tart=FakeTart(calls), sh=fake_sh(calls, password_still_works=True), say=said.append)
    assert any("still accepts SSH sign-ins by password" in s for s in said)


def test_a_create_that_fails_half_way_leaves_nothing_behind(home, monkeypatch):
    on_a_mac(monkeypatch)
    calls = []
    tart = FakeTart(calls)

    def no_python(args, kw):
        if args[0] == "ssh" and args[-1] == "bash -l -s":
            return subprocess.CompletedProcess(args, 3, "no Python 3.10 or newer in the guest", "")
    with pytest.raises(RuntimeError, match="setting up the guest failed: no Python 3.10 or newer"):
        vm.create("work", tart=tart, sh=fake_sh(calls, fail=no_python), say=lambda s: None)
    assert vm.names() == [] and not (home / "work").exists() and tart.vms == set() and tart.running == set()

    def wrong_password(args, kw):
        if args[0] == "ssh" and "PubkeyAuthentication=no" in args:
            return subprocess.CompletedProcess(args, 255, "", "admin@192.168.64.9: Permission denied (password).")
    with pytest.raises(RuntimeError, match="refused the password for admin.*LEGATO_VM_PASSWORD"):
        vm.create("work", tart=tart, sh=fake_sh(calls, fail=wrong_password), say=lambda s: None)
    assert vm.names() == []


def test_create_refuses_what_it_cannot_make(home, monkeypatch):
    with pytest.raises(RuntimeError, match="need an Apple silicon Mac"):
        monkeypatch.setattr(vm.sys, "platform", "linux")
        vm.create()
    on_a_mac(monkeypatch)
    with pytest.raises(RuntimeError, match="lower-case letters, digits and hyphens"):
        vm.create("My VM", tart=FakeTart([]), sh=fake_sh([]))
    tart = FakeTart([])
    tart.vms.add("taken")
    with pytest.raises(RuntimeError, match="already a VM named taken"):
        vm.create("taken", tart=tart, sh=fake_sh([]))

    def missing(args, **kw):
        raise FileNotFoundError("tart")
    with pytest.raises(RuntimeError, match="Tart is not installed"):
        vm.create("new", sh=missing)


def test_start_stop_and_delete(home, monkeypatch):
    on_a_mac(monkeypatch)
    calls = []
    tart = FakeTart(calls)
    vm.create("work", tart=tart, sh=fake_sh(calls), say=lambda s: None)
    del calls[:]
    def shuts_down(args, kw):                                    # the guest powers off when told to from inside
        if "shutdown" in args[-1]:
            tart.running.discard("work")
    vm.stop("work", tart=tart, sh=fake_sh(calls, fail=shuts_down))
    # shut down from inside first, so the guest's last writes reach its disk; then the VM is stopped
    assert calls[0][-2] == "sync; sleep 1; sudo -n shutdown -h now" and calls[-1] == ["tart", "stop", "work"]
    del calls[:]
    monkeypatch.setattr(vm, "start", lambda name, **kw: tart.running.add(name))
    said = []
    assert vm.ready("work", tart=tart, say=said.append) == home / "work" / "ssh_config"
    assert said == ["Starting the VM work..."]
    assert vm.ready("someone-elses-alias", tart=tart) is None    # not one of ours: their own SSH config applies
    vm.delete("work", tart=tart)
    assert vm.names() == [] and tart.vms == set()
    with pytest.raises(RuntimeError, match="no VM named work: `legato vm create work` makes it"):
        vm.stop("work", tart=tart)


def test_vm_is_a_desktop_by_name_everywhere(home, monkeypatch, capsys):
    assert config.desktop_spec("vm") == "vm" and config.desktop_spec("vm:legato-2") == "vm:legato-2"
    assert not config.is_own("vm") and not config.is_own("vm:legato-2")
    with pytest.raises(ValueError):
        config.desktop_spec("vm:bad name")
    assert vm.spec_name("vm") is None and vm.spec_name("vm:a") == "a" and not vm.is_spec("docker")
    opened = []

    def desktop(name, confirm=None, **kw):
        opened.append((name, confirm))
        return SimpleNamespace(close=lambda: None, describe=lambda: f"the macOS VM {name}")
    monkeypatch.setattr(vm, "desktop", desktop)
    env, close, what = open_desktop("vm:legato-2", confirm=safety.deny)
    assert what == "the macOS VM legato-2" and opened == [("legato-2", safety.deny)]
    open_desktop("vm", confirm=None)
    assert opened[-1] == (None, None)                            # --yes: nothing is asked

    # the MCP server: a saved or named vm desktop is served from inside that guest, like --mac-vm
    connected = []
    monkeypatch.setattr(mac_vm, "connect", lambda options: connected.append(options.mac_vm))
    assert mcp_server.main(["--sandbox", "vm:legato-2"]) == 0 and connected == ["legato-2"]
    with pytest.raises(SystemExit):
        mcp_server.main(["--sandbox", "vm"])
    assert "there is no VM yet" in capsys.readouterr().err


def test_ssh_goes_through_the_guests_own_settings(tmp_path):
    plain = mac_vm.ssh_command("guest", "true")
    own = mac_vm.ssh_command("guest", "true", config=tmp_path / "ssh_config")
    assert own[:3] == ["ssh", "-F", str(tmp_path / "ssh_config")] and own[3:] == plain[1:]


def test_the_command_line(home, capsys, monkeypatch):
    from legato.__main__ import main
    assert main(["vm"]) == 0 and "legato vm create [NAME]" in capsys.readouterr().out
    monkeypatch.setattr(vm.Tart, "ip", lambda self, name, wait_s=0: None)
    assert main(["vm", "list"]) == 0 and "No VMs yet" in capsys.readouterr().out
    assert main(["vm", "stop", "nope"]) == 1 and "no VM named nope" in capsys.readouterr().err
    assert main(["vm", "delete", "nope", "--yes"]) == 1

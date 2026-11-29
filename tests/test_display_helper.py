"""The display helper across real processes: each client here is its own Python process, and so is the helper they
share. Only the displays are fake (numbers the helper hands out) and the app the clients open windows in."""
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(os.name == "nt", reason="the display helper is for macOS: Unix sockets and flock")
DRIVER = str(Path(__file__).with_name("display_client.py"))


class Client:
    def __init__(self, folder):
        self.p = subprocess.Popen([sys.executable, DRIVER, "client", str(folder)], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, text=True)

    def send(self, do, **fields):
        self.p.stdin.write(json.dumps({"do": do, **fields}) + "\n")
        self.p.stdin.flush()

    def answer(self):
        line = self.p.stdout.readline()
        assert line, "the client process ended"
        return json.loads(line)

    def ask(self, do, **fields):
        self.send(do, **fields)
        return self.answer()

    def exit(self):                          # an ordinary end: stdin closes and the process runs its exit handlers
        self.p.stdin.close()
        assert self.p.wait(timeout=20) == 0

    def kill(self):                          # a crash: nothing in the process runs
        self.p.kill()
        self.p.wait()


class Rig:
    def __init__(self):
        # A Unix socket's path is short (104 bytes on macOS), and pytest's tmp_path is not.
        self.folder = Path(tempfile.mkdtemp(prefix="lg-", dir="/tmp"))
        self.socket = self.folder / "displays.sock"
        self.clients, self.helpers = [], set()

    def client(self):
        self.clients.append(Client(self.folder))
        return self.clients[-1]

    def raw(self, *messages):
        """The helper's answers to `messages` on one new connection, or None when no helper is listening."""
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(10)
            try:
                s.connect(str(self.socket))
            except OSError:
                return None
            lines = s.makefile("rw")
            out = []
            try:
                for message in ({"op": "hello", "pid": os.getpid(), "protocol": 1}, *messages):
                    lines.write(json.dumps(message) + "\n")
                    lines.flush()
                    out.append(json.loads(lines.readline()))
            except (OSError, ValueError):    # it was killed with this connection waiting
                return None
            self.helpers.add(out[0]["pid"])
            return out[1:]

    def status(self):
        return self.raw({"op": "status"})[0]

    def counts(self):
        return {k: self.status()[k] for k in ("created", "removed", "connected", "in_use")}

    def until(self, done, wait_s=10.0):
        end = time.monotonic() + wait_s
        while not done():
            assert time.monotonic() < end, "timed out"
            time.sleep(0.05)

    def cli(self, command):
        return subprocess.run([sys.executable, DRIVER, "helper", command, "--socket", str(self.socket)],
                              capture_output=True, text=True, timeout=20).stdout.strip()

    def close(self):
        for c in self.clients:
            c.kill()
        self.raw()
        for pid in self.helpers:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        shutil.rmtree(self.folder, ignore_errors=True)


@pytest.fixture
def rig():
    r = Rig()
    try:
        yield r
    finally:
        r.close()


def test_a_client_that_exits_leaves_its_display_for_the_next_client(rig):
    a = rig.client()
    first = a.ask("open")
    assert first["new"] and first["on_display"]
    assert rig.counts() == {"created": 1, "removed": 0, "connected": 1, "in_use": 1}
    a.exit()                                                               # with its desktop still open
    rig.until(lambda: rig.counts()["in_use"] == 0)
    b = rig.client()
    second = b.ask("open")
    assert second["display"] == first["display"]
    assert second["new"] and second["on_display"] and b.ask("use", i=0) == {"typed": 2, "own_window": True}
    assert rig.counts() == {"created": 1, "removed": 0, "connected": 1, "in_use": 1}
    assert b.ask("close", i=0) == {}
    assert rig.counts() == {"created": 1, "removed": 0, "connected": 1, "in_use": 0}
    third = b.ask("open")                                                  # and again within one client
    assert third["display"] == first["display"] and third["new"] and third["window"] != second["window"]


def test_killing_one_of_two_clients_frees_its_display_and_leaves_the_others_alone(rig):
    a, b = rig.client(), rig.client()
    one, two = a.ask("open"), b.ask("open")
    assert one["display"] != two["display"]
    assert rig.counts() == {"created": 2, "removed": 0, "connected": 2, "in_use": 2}
    a.kill()
    rig.until(lambda: rig.counts()["in_use"] == 1)
    held = [d for d in rig.status()["displays"] if d["in_use"]]
    assert [(d["id"], d["pid"]) for d in held] == [(two["display"], b.p.pid)]
    assert b.ask("use", i=0) == {"typed": 2, "own_window": True}           # the survivor still works its seat
    c = rig.client()
    assert c.ask("open")["display"] == one["display"]                      # the killed client's display, kept
    assert b.ask("use", i=0) == {"typed": 2, "own_window": True}
    assert rig.counts() == {"created": 2, "removed": 0, "connected": 2, "in_use": 2}


def test_a_seat_with_two_windows_holds_one_lease_and_its_display_stays_for_the_next_process(rig):
    a = rig.client()
    first = a.ask("seat")
    assert first["windows"] == [1, 2] and first["at"] == [16, 644] and first["typed"] == 2 and first["in_active"]
    assert rig.counts() == {"created": 1, "removed": 0, "connected": 1, "in_use": 1}
    a.kill()                                                               # with both windows open
    rig.until(lambda: rig.counts()["in_use"] == 0)
    b = rig.client()
    second = b.ask("seat")
    assert second["display"] == first["display"] and second["in_active"]
    assert rig.counts() == {"created": 1, "removed": 0, "connected": 1, "in_use": 1}
    assert b.ask("seat")["display"] != first["display"]                    # a second seat at once: its own display
    assert rig.counts() == {"created": 2, "removed": 0, "connected": 2, "in_use": 2}


def test_a_release_that_comes_late_does_not_free_the_next_clients_display(rig):
    a, b = rig.client(), rig.client()
    old = a.ask("claim")
    assert a.ask("release", i=0) == {"released": True}
    new = b.ask("claim")
    assert new["display"] == old["display"] and new["lease"] != old["lease"]
    assert a.ask("release", i=0) == {"released": False}                    # the same release again, from A itself
    assert rig.counts()["in_use"] == 1
    # and A's lease replayed by another process, and B's own lease tried from a connection that is not B's
    assert rig.raw({"op": "release", "helper": old["helper"], "lease": old["lease"]}) == [{"released": False}]
    assert rig.raw({"op": "release", "helper": new["helper"], "lease": new["lease"]}) == [{"released": False}]
    a.kill()                                                               # nor does A going take it back
    time.sleep(0.3)
    assert rig.status()["displays"] == [{"id": new["display"], "width": 1280, "height": 800, "in_use": True,
                                         "pid": b.p.pid}]
    assert b.ask("release", i=0) == {"released": True}
    assert rig.counts() == {"created": 1, "removed": 0, "connected": 1, "in_use": 0}


def test_a_lease_from_a_helper_that_restarted_fails_and_says_so(rig):
    a = rig.client()
    seat, spare = a.ask("open"), a.ask("claim")
    first = rig.status()
    os.kill(first["pid"], signal.SIGKILL)
    rig.until(lambda: rig.raw() is None)
    b = rig.client()
    taken = b.ask("open")                                                  # starts a new helper
    assert rig.status()["helper"] != first["helper"]
    assert taken["display"] == seat["display"]                             # the same number, another helper's display
    lost = a.ask("use", i=0)
    assert lost["error"] == "LeaseLost" and "display helper stopped or restarted" in lost["message"]
    assert a.ask("release", i=0)["error"] == "LeaseLost"
    said, = rig.raw({"op": "release", "helper": spare["helper"], "lease": spare["lease"]})
    assert said["error"] == "helper_restarted"
    assert a.ask("close", i=0) == {}                                       # closing the lost desktop is still fine
    assert rig.counts() == {"created": 1, "removed": 0, "connected": 1, "in_use": 1}
    assert b.ask("use", i=0) == {"typed": 2, "own_window": True}
    again = a.ask("open")                                                  # and A can start over
    assert again["display"] != taken["display"] and a.ask("use", i=1) == {"typed": 2, "own_window": True}


def test_releasing_idle_displays_disconnects_those_and_reports_the_ones_in_use(rig):
    a, b, c = rig.client(), rig.client(), rig.client()
    a.ask("open")
    b.ask("open")
    b.ask("close", i=0)
    assert c.ask("release_idle") == {"released": [1, 1]}                   # from a client that holds nothing
    assert c.ask("release_idle") == {"released": [0, 1]}
    assert a.ask("use", i=0) == {"typed": 2, "own_window": True}
    assert rig.cli("release") == "disconnected 0 virtual displays; 1 still in use by open desktops"
    assert rig.cli("status").splitlines()[1].split() == ["display", "1", "1280x800", "held", "by", "pid", str(a.p.pid)]
    a.ask("close", i=0)
    assert rig.cli("release") == "disconnected 1 virtual display"
    assert rig.counts() == {"created": 2, "removed": 2, "connected": 0, "in_use": 0}
    assert a.ask("release_idle") == {"released": [0, 0]}


def test_an_idle_display_of_the_size_asked_for_is_used_first_and_only_an_idle_one_is_replaced(rig):
    a, b = rig.client(), rig.client()
    held = a.ask("claim", width=900, height=600)
    other = b.ask("claim", width=1024, height=768)
    b.ask("release", i=0)
    # none idle at 1280x800: the idle 1024x768 one is replaced; the 900x600 one is in use and stays
    new = b.ask("claim")
    assert new["display"] not in (held["display"], other["display"])
    assert [(d["id"], d["width"], d["in_use"]) for d in rig.status()["displays"]] == [
        (held["display"], 900, True), (new["display"], 1280, True)]
    assert rig.counts() == {"created": 3, "removed": 1, "connected": 2, "in_use": 2}
    b.ask("release", i=1)
    a.ask("release", i=0)
    # both idle now: each size gets its own display back, whichever order they are asked for in
    assert b.ask("claim")["display"] == new["display"]
    assert b.ask("claim", width=900, height=600)["display"] == held["display"]
    assert rig.counts() == {"created": 3, "removed": 1, "connected": 2, "in_use": 2}


def test_clients_that_start_at_the_same_moment_share_one_helper(rig):
    clients = [rig.client() for _ in range(4)]
    for c in clients:
        c.send("claim")
    got = [c.answer() for c in clients]
    assert len({g["helper"] for g in got}) == 1 and len({g["display"] for g in got}) == 4
    assert rig.counts() == {"created": 4, "removed": 0, "connected": 4, "in_use": 4}


def test_an_mcp_server_that_stops_leaves_its_display_for_the_next_server(rig):
    a = rig.client()
    assert a.ask("mcp", tool="desktop_open", args={"app": "Safari"})["said"].startswith("desktop_id: ")
    a.exit()                                                               # its desktop was never closed
    rig.until(lambda: rig.counts()["in_use"] == 0)
    b, c = rig.client(), rig.client()
    opened = b.ask("mcp", tool="desktop_open", args={"app": "Safari"})["said"]
    assert rig.counts() == {"created": 1, "removed": 0, "connected": 1, "in_use": 1}
    assert c.ask("mcp", tool="desktop_release_displays")["said"] == (
        "disconnected 0 virtual displays; 1 still in use by open desktops (close them, then call this again)")
    b.ask("mcp", tool="desktop_close", args={"desktop_id": opened.split()[1]})
    assert c.ask("mcp", tool="desktop_release_displays")["said"] == "disconnected 1 virtual display"
    assert rig.counts() == {"created": 1, "removed": 1, "connected": 0, "in_use": 0}


def test_the_helper_stays_while_it_holds_a_display_and_exits_once_it_has_none_and_no_client(rig):
    a = rig.client()
    a.ask("claim")
    a.exit()
    time.sleep(2.5)                                                        # past the 1 s these helpers linger
    assert rig.counts() == {"created": 1, "removed": 0, "connected": 1, "in_use": 0}
    helper = rig.status()["pid"]
    assert rig.cli("release") == "disconnected 1 virtual display"

    def exited():                                                          # (asking it would keep it running)
        try:
            os.kill(helper, 0)
        except OSError:
            return True
        return False
    rig.until(exited)
    assert rig.cli("status") == "no display helper is running: no Legato display is connected"
    assert rig.cli("release") == "no display helper is running: no Legato display is connected"
    assert rig.raw() is None                                               # and asking did not start one

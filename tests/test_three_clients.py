"""Three MCP clients, one after another, on one virtual display (tests/three_clients.py). Here it runs as the
rehearsal: every process is real (the clients' MCP servers, the display helper) and only Safari, its page and the
displays are fake. The same script against real displays is the last test, which is opt-in."""
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

pytest.importorskip("mcp")
pytestmark = pytest.mark.skipif(os.name == "nt", reason="the display helper is for macOS: Unix sockets and flock")
SCRIPT = str(Path(__file__).with_name("three_clients.py"))
LIVE = sys.platform == "darwin" and os.environ.get("LEGATO_TEST_BACKGROUND") == "1"


def rehearse(*args):
    """Run the rehearsal; returns (exit status, the result it wrote, what it printed)."""
    # A Unix socket's path is short (104 bytes on macOS), and pytest's tmp_path is not.
    folder = Path(tempfile.mkdtemp(prefix="lg-", dir="/tmp"))
    result = {}
    try:
        env = {k: v for k, v in os.environ.items() if k != "LEGATO_TEST_BACKGROUND"}
        run = subprocess.run([sys.executable, SCRIPT, "--offline", str(folder), "--out", str(folder / "result.json"), *args],
                             capture_output=True, text=True, timeout=180, env=env)
        if (folder / "result.json").exists():
            result = json.loads((folder / "result.json").read_text())
        return run.returncode, result, run.stdout + run.stderr
    finally:
        helpers = {c["helper pid"] for c in result.get("summary", {}).get("per client", []) if c.get("helper pid")}
        end = time.monotonic() + 6               # the fake helper exits by itself once its display is released
        for pid in helpers:
            while time.monotonic() < end:
                try:
                    os.kill(pid, 0)
                except OSError:
                    break
                time.sleep(0.1)
            else:
                os.kill(pid, signal.SIGKILL)
        shutil.rmtree(folder, ignore_errors=True)


def test_three_clients_one_after_another_use_one_display_a_new_window_each_and_their_own_text():
    status, result, said = rehearse()
    summary = result["summary"]
    assert status == 0 and summary["accepted"] and summary["stopped"] is None, said
    assert all(summary["checks"].values()), summary["checks"]
    clients = summary["per client"]
    assert [c["client"] for c in clients] == [1, 2, 3]
    assert len({c["display id"] for c in clients}) == 1
    assert len({c["server pid"] for c in clients}) == 3 and len({c["helper pid"] for c in clients}) == 1
    windows = [w for c in clients for w in c["new Safari window"]]
    assert len(windows) == 3 == len(set(windows)) and not set(windows) & set(summary["Safari windows before the run"])
    assert len({c["token"] for c in clients}) == 3 and all(c["its page received"] == [c["token"]] for c in clients)
    assert summary["release said"] == "disconnected 1 virtual display"
    assert summary["release again said"] == "disconnected 0 virtual displays"
    assert summary["helper's own count after release (made, removed, connected)"] == [1, 1, 0]
    # client 2 went with its desktop open, and the display stayed for client 3
    assert [c["helper counts after it stopped"] for c in result["clients"]] == [[1, 0, 1, 0]] * 3
    if sys.platform == "darwin":                 # and nothing here reached the Mac's real screens
        assert (summary["WindowServer log: displays connected"], summary["WindowServer log: displays removed"]) == (0, 0)


@pytest.mark.parametrize("fault, stopped, counted", [
    ("token", "client 2's token did not come back", [1, 1, 0]),
    ("window", "Safari did not create a new agent window", [1, 1, 0]),
    ("display", "a second display was made: helper has made 2 and has 1 connected", [2, 2, 0]),
])
def test_the_run_stops_at_the_first_client_that_fails_and_releases_the_display(fault, stopped, counted):
    status, result, said = rehearse("--fault", fault)
    summary = result["summary"]
    assert status == 1 and not summary["accepted"], said
    assert stopped in summary["stopped"] and summary["stopped"].startswith("client 2"), summary["stopped"]
    assert summary["clients run"] == 2 and summary["per client"][0]["token ok"]      # client 3 was never started
    assert summary["release again said"] == "disconnected 0 virtual displays"
    assert summary["helper's own count after release (made, removed, connected)"] == counted
    if sys.platform == "darwin":
        assert (summary["WindowServer log: displays connected"], summary["WindowServer log: displays removed"]) == (0, 0)


@pytest.mark.skipif(not LIVE, reason="macOS, with LEGATO_TEST_BACKGROUND=1 (it connects a real display and opens "
                                     "Safari windows: start it from an ordinary desktop Space, Safari not in front)")
def test_three_clients_reuse_one_real_display():
    out = Path(tempfile.mkdtemp(prefix="lg-")) / "result.json"
    try:
        run = subprocess.run([sys.executable, SCRIPT, "--idle", "5", "--after-steps", "0", "--out", str(out)],
                             capture_output=True, text=True, timeout=600)
        assert run.returncode == 0, run.stdout[-3000:] + run.stderr[-1000:]
        summary = json.loads(out.read_text())["summary"]
        assert summary["accepted"] and all(summary["checks"].values()), summary
        assert (summary["WindowServer log: displays connected"], summary["WindowServer log: displays removed"]) == (1, 1)
    finally:
        shutil.rmtree(out.parent, ignore_errors=True)

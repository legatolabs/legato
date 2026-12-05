"""SDK pieces without a model: action parsing, the E2B adapter (one remote call per action), the in-sandbox helper on a
real X display, and typing with control keys."""
import base64
import json
import os
import shutil
import struct
import subprocess
import sys
import time
import zlib
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import legato  # noqa: E402
from legato import actions as A  # noqa: E402
from legato.desktops import env as E  # noqa: E402


def png(w=1024, h=768, color=(255, 255, 255)) -> bytes:
    raw = b"".join(b"\x00" + bytes(color) * w for _ in range(h))
    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + \
        chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


class FakeCommands:
    def __init__(self, log):
        self.log = log

    def run(self, cmd, timeout=None, background=False):
        self.log.append(cmd)
        out = json.dumps({"act_s": 0.01, "settle_s": 0.2, "capped": False, "grabs": 7,
                          "png": base64.b64encode(png(800, 600)).decode()}) if "legato_step" in cmd else ""
        return type("R", (), {"stdout": out, "stderr": "", "exit_code": 0})()


class FakeSandbox:
    def __init__(self):
        self.log, self.files_written = [], {}
        self.commands = FakeCommands(self.log)
        self.files = type("F", (), {"write": lambda _s, p, d: self.files_written.__setitem__(p, d)})()
        self.killed = False

    def screenshot(self):
        return png()

    def left_click(self):
        self.log.append("left_click")

    double_click = right_click = left_click

    def write(self, text):
        self.log.append(f"write {text}")

    def scroll(self, d, n):
        self.log.append(f"scroll {d}")

    def kill(self):
        self.killed = True


def test_parse_tolerates_model_shapes():
    for args in ({"action": "left_click", "coordinate": [500, 500]}, {"action": "click", "x": "500", "y": "500"},
                 {"action": "click", "point": "(500, 500)"}):
        a, _ = A.parse(args, 1024, 768)
        assert (a.type, a.x, a.y) == ("click", 512, 384)
    assert A.parse({"action": "hotkey", "keys": ["ctrl", "s"]}, 1024, 768)[0].keys == "ctrl+s"
    assert A.parse({"action": "key", "keys": "enter"}, 1024, 768)[0].keys == "Return"
    assert A.parse({"action": "fly"}, 1024, 768)[0] is None
    assert A.parse({"action": "click"}, 1024, 768)[0] is None


def test_triple_click_everywhere():
    for name in ("triple_click", "tripleclick", "left_triple_click"):
        a, why = A.parse({"action": name, "coordinate": [500, 500]}, 1024, 768)
        assert (a.type, a.x, a.y) == ("triple_click", 512, 384), why
    assert A.parse({"action": "triple_click"}, 1024, 768)[0] is None          # needs a point
    cmds, extra = E.xdotool_cmds(A.Action("triple_click", x=5, y=6))
    assert cmds == [["xdotool", "mousemove", "5", "6", "click", "--repeat", "3", "--delay", "60", "1"]] and extra == 0
    sb = FakeSandbox()
    env = legato.attach(sb)
    env._sdk_execute(A.Action("triple_click", x=5, y=6))                    # the SDK path: one timed xdotool call
    assert sb.log[-1] == "xdotool mousemove 5 6 click --repeat 3 --delay 60 1"
    from legato.rl.collect import to_pyautogui
    assert to_pyautogui(A.Action("triple_click", x=5, y=6)) == "pyautogui.tripleClick(5, 6)"
    assert "triple_click" in legato.loop.replies.CLAUDE_STYLE_ACTIONS


def test_e2b_adapter_uses_one_call_per_action():
    sb = FakeSandbox()
    env = legato.attach(sb)
    assert env.helper and E.HELPER_PATH in sb.files_written
    n = len(sb.log)
    obs = env.act(legato.Action("click", x=10, y=20))
    calls = sb.log[n:]
    assert len(calls) == 1 and "xdotool" in calls[0] and "mousemove" in calls[0] and "--sync" not in calls[0]
    assert env.last["settle_s"] == 0.2 and obs.width == 800      # the frame came back in the same call


@pytest.mark.parametrize("adapter", ["callbacks", "e2b_fallback"])
@pytest.mark.parametrize("changing", [False, True], ids=["settled", "hit_cap"])
def test_client_side_wait_returns_its_last_full_frame(adapter, changing):
    captured = []

    def shot():
        frame = png(64, 48, (len(captured) if changing else 0, 0, 0))
        captured.append(frame)
        return frame

    if adapter == "callbacks":
        env = legato.attach(screenshot=shot, execute=lambda action: None)
    else:
        sb = FakeSandbox()
        sb.screenshot = shot
        sb.files = None       # no helper installation, so the SDK supplies the screenshots
        env = legato.attach(sb)
        assert not env.helper
    now = [0.0]
    env.waiter.clock = lambda: now[0]
    env.waiter.sleep = lambda seconds: now.__setitem__(0, now[0] + seconds)
    obs = env.act(legato.Action("click", x=10, y=10))
    assert (obs.width, obs.height) == (64, 48) and obs.screenshot == captured[-1]
    assert len(captured) == env.waiter.grabs and env.waiter.capped == int(changing)
    assert env.last["obs_s"] == 0.0
    env.observe()
    assert len(captured) == env.waiter.grabs + 1


def test_digest_only_wait_still_captures_the_observation():
    frame = png(64, 48)
    env = legato.attach(screenshot=lambda: frame, execute=lambda action: None)
    env.waiter = legato.desktops.settle.Waiter(lambda: b"comparison key", replaced_sleep_s=0)
    assert env.act(legato.Action("key", keys="Return")).screenshot == frame


def test_custom_observation_can_redact_the_frame_after_settle():
    class Redacted(E.Env):
        def observe(self):
            return E.Obs(png(1, 1), 1, 1)

    env = Redacted(lambda: png(64, 48), lambda action: None)
    env.waiter.replaced = 0
    assert env.act(legato.Action("key", keys="Return")).screenshot == png(1, 1)


@pytest.mark.skipif(not (shutil.which("Xvfb") and shutil.which("xdotool")), reason="needs Xvfb and xdotool")
def test_helper_script_on_a_real_display(tmp_path):
    disp = ":97"
    x = subprocess.Popen(["Xvfb", disp, "-screen", "0", "640x480x24"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        time.sleep(1.0)
        p = tmp_path / "h.py"
        p.write_text(E.HELPER)
        spec = {"cmds": [["xdotool", "mousemove", "10", "10"]], "rule": legato.desktops.settle.LOCAL_RULES["click"]}
        if not shutil.which("xwd") and not shutil.which("scrot"):
            pytest.skip("no xwd or scrot to grab the framebuffer")
        out = subprocess.run([sys.executable, str(p), json.dumps(spec)], capture_output=True, text=True,
                             env={**os.environ, "DISPLAY": disp}, timeout=30)
        r = json.loads(out.stdout.strip().splitlines()[-1])
        assert not r["capped"] and 0.4 <= r["settle_s"] < 1.5 and r["grabs"] >= 3
        spec["shot"] = True
        out = subprocess.run([sys.executable, str(p), json.dumps(spec)], capture_output=True, text=True,
                             env={**os.environ, "DISPLAY": disp}, timeout=30)
        r = json.loads(out.stdout.strip().splitlines()[-1])
        assert base64.b64decode(r["png"])[:4] == b"\x89PNG"
    finally:
        x.kill()


def test_typing_splits_control_keys():
    cmds = E.type_cmds("Total\t\t=SUM(C2:C8)\t=SUM(D2:D8)\n")
    keys = [c for c in cmds if c[:2] == ["xdotool", "key"]]
    assert [k[2] for k in keys] == ["Tab", "Tab", "Tab", "Return"]
    assert all(cmds[cmds.index(k) + 1][0] == "sleep" for k in keys)
    typed = "".join(c[-1] for c in cmds if c[:2] == ["xdotool", "type"])
    assert typed == "Total=SUM(C2:C8)=SUM(D2:D8)"
    assert E.type_cmds("plain text") == [["xdotool", "type", "--delay", str(E.TYPE_DELAY_MS), "--", "plain text"]]


def test_fixed_wait_replaces_the_ready_wait():
    done = []
    env = legato.attach(screenshot=lambda: png(64, 48), execute=lambda a: done.append(a.type), fixed_wait_s=0.2)
    t = time.monotonic()
    obs = env.act(legato.Action("click", x=1, y=1))
    assert done == ["click"] and env.last["settle_s"] == 0.2 and time.monotonic() - t >= 0.2 and obs.width == 64

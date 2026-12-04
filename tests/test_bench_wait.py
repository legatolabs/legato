"""`legato bench wait`: the same scripted actions with a fixed sleep and with Legato's wait, compared. The comparison
is tested here with a fake desktop; with LEGATO_TEST_DOCKER_IMAGE set it also runs on the real desktop image."""
from __future__ import annotations

import io
import json
import os
import shutil
import subprocess

import pytest
from PIL import Image

from legato.__main__ import main
from legato.actions import Action
from legato.rl.bench import wait


def screen(marks=(), size=(200, 120)) -> bytes:
    """A grey screen with a white pixel at each (x, y) in `marks`."""
    im = Image.new("RGB", size, (40, 40, 40))
    for xy in marks:
        im.putpixel(xy, (255, 255, 255))
    out = io.BytesIO()
    im.save(out, "PNG")
    return out.getvalue()


def test_two_screens_are_compared_outside_the_toolbar_strip():
    assert wait.differing_pixels(screen(), screen()) == 0
    assert wait.differing_pixels(screen(), screen([(5, 5), (6, 5), (7, 5)])) == 3
    clock = [(x, 119 - y) for x in range(40) for y in range(wait.TOOLBAR_PX)]      # the strip's clock ticked
    assert wait.differing_pixels(screen(), screen(clock)) == 0
    assert wait.differing_pixels(screen(), screen([(5, 119 - wait.TOOLBAR_PX)])) == 1    # the row above it counts
    assert wait.differing_pixels(screen(), screen(size=(100, 100))) == 200 * 120        # another size: all of it


class Desk:
    """A desktop whose screen after action k shows k marks; with Legato's wait, `early` actions come back one mark
    short (the screen was read before the action's effect was drawn)."""
    made: list = []

    def __init__(self, early=()):
        self.fixed_wait_s, self.last, self.n, self.early, self.closed = None, {}, 0, set(early), False
        self.seen: list = []
        Desk.made.append(self)

    def observe(self):
        return type("Obs", (), {"screenshot": screen()})()

    def act(self, action):
        self.seen.append((action.type, self.fixed_wait_s))
        if self.fixed_wait_s is not None or action.text == "setup\n":
            self.last = {"settle_s": self.fixed_wait_s or 0.1}
            shown = self.n = self.n + (action.text != "setup\n")
        else:
            self.n += 1
            self.last = {"settle_s": 0.5, "capped": self.n == 2}
            shown = self.n - (self.n in self.early)
        return type("Obs", (), {"screenshot": screen([(i * 2, 10) for i in range(shown * 25)])})()

    def close(self):
        self.closed = True


def fake(early=()):
    def make(width, height):
        d = Desk(early)
        return d.close, d
    return make


def test_the_comparison_counts_the_wait_and_the_screens_an_agent_would_get(monkeypatch):
    Desk.made.clear()
    monkeypatch.setattr(wait, "SETUP", [Action("type", text="setup\n")])
    script = [(Action("click", x=1, y=1), "click"), (Action("type", text="a\n"), "type"),
              (Action("key", keys="ctrl+l"), "the slow one")]
    res = wait.compare(fake(early={3}), sleep_s=2.0, repeat=2, script=script)
    assert res["fixed_wait_s"] == 6.0 and res["settle_wait_s"] == 1.5 and res["wait_ratio"] == 0.25
    assert res["same_screens"] == 4 and res["screens"] == 6
    assert [r["same_screen"] for r in res["rows"]] == [2, 2, 0] and res["rows"][1]["hit_cap"] == 2
    assert all(d.closed for d in Desk.made) and len(Desk.made) == 4          # a fresh desktop for every run
    # the setup actions run with Legato's wait in both runs, before the fixed sleep is switched on
    assert Desk.made[0].seen[0] == ("type", None) and Desk.made[0].seen[1] == ("click", 2.0)
    text = wait.table(res)
    assert "waiting for the screen: 6.0 s with a fixed 2 s sleep, 1.5 s with Legato's wait (0.25x)" in text
    assert "the agent would be given the same screen after 4 of 6 actions" in text
    assert "the slow one" in text and "0 of 2" in text and json.dumps(res)   # the result is plain JSON
    assert res["shorter"] == [] and "shorter fixed sleep" not in text


def test_shorter_fixed_sleeps_are_compared_with_the_same_reference_screens(monkeypatch):
    Desk.made.clear()
    monkeypatch.setattr(wait, "SETUP", [])
    script = [(Action("click", x=1, y=1), "click"), (Action("type", text="a\n"), "type")]
    res = wait.compare(fake(), sleep_s=2.0, script=script, shorter=(0.0, 0.5))
    assert [o["sleep_s"] for o in res["shorter"]] == [0.0, 0.5] and len(Desk.made) == 4
    assert res["shorter"][1]["wait_s"] == 1.0 and res["shorter"][1]["same_screens"] == 2
    assert res["shorter"][1]["same_by_action"] == [1, 1]
    text = wait.table(res)
    assert "a shorter fixed sleep, on the same script (screens compared with the 2 s run):" in text
    assert "0.5 s sleep:" in text and "the same screen after 2 of 2" in text


def test_the_script_ends_with_the_case_a_screen_wait_cannot_see():
    assert "sleep 1" in wait.SCRIPT[-1][0].text and "limit" in wait.SCRIPT[-1][1]
    assert all(a.type != "wait" for a, _ in wait.SCRIPT) and len(wait.SCRIPT) == 20


def test_the_command_line(capsys, monkeypatch):
    assert main(["bench"]) == 0 and "legato bench wait" in capsys.readouterr().out
    for bad in (["--desktop", "screen"], ["--desktop", "app:Notes"], ["--desktop", "vm"], ["--repeat", "0"]):
        with pytest.raises(SystemExit):
            main(["bench", "wait", *bad])
    assert "not your own screen" in capsys.readouterr().err
    monkeypatch.setattr(wait, "compare", lambda make, sleep, repeat, say, shorter: {
        "sleep_s": sleep, "repeat": repeat, "shorter": list(shorter)})
    assert main(["bench", "wait", "--sleep", "5", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"sleep_s": 5.0, "repeat": 1, "shorter": [0.0, 0.5]}
    assert main(["bench", "wait", "--shorter", "--json"]) == 0             # none: only the two main runs
    assert json.loads(capsys.readouterr().out)["shorter"] == []
    with pytest.raises(SystemExit):
        main(["bench", "wait", "--shorter", "3"])                          # not shorter than the 2 s reference


def _docker_image():
    img = os.environ.get("LEGATO_TEST_DOCKER_IMAGE", "")
    if not img or not shutil.which("docker"):
        return None
    return img if subprocess.run(["docker", "image", "inspect", img], capture_output=True).returncode == 0 else None


@pytest.mark.skipif(_docker_image() is None, reason="set LEGATO_TEST_DOCKER_IMAGE to a built desktop image")
def test_on_a_real_desktop_the_wait_is_shorter_and_the_screens_match():
    from legato import providers
    res = wait.compare(providers.load("docker:" + _docker_image()), sleep_s=2.0)
    assert res["settle_wait_s"] < 0.6 * res["fixed_wait_s"]
    # every screen but the last (a command that prints after a second of silence) is the one a 2 s sleep shows
    assert [r["same_screen"] for r in res["rows"][:-1]] == [1] * (len(wait.SCRIPT) - 1), wait.table(res)

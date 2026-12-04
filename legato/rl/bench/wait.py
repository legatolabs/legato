"""The wait, measured by itself: the same scripted actions on a desktop, once with a fixed sleep after every action and
once with Legato's wait, which returns when the screen stops changing. No model and no API key.

    legato bench wait                 # needs Docker; about two minutes
    legato bench wait --sleep 5       # a longer fixed sleep; Anthropic's reference loop sleeps 2 s (the default)
    legato bench wait --desktop my_desktop.py:desktop --json

Each run starts from a fresh desktop and performs the same actions: typing commands in a terminal, opening and closing
a menu and a second window, selecting text. Most are drawn within half a second; two take about a second to finish
(a job printing its progress), as a page load does. After each action it records how long the loop waited and keeps the
screenshot an agent would be given next. The report says how long each run waited, and for how many actions the two
runs gave the agent the same screen. It also runs shorter fixed sleeps (0 and 0.5 s), because the obvious fix is to
sleep less: the report shows how many screens that gets wrong. The last action is there to show the limit: a command that prints after a second
of silence. A wait that watches the screen returns before that line appears; a fixed 2 s sleep catches it, and misses
anything slower.
"""
from __future__ import annotations

import argparse
import io
import json
import sys
import time
from typing import Any, Callable

from legato.actions import Action

TOOLBAR_PX = 24          # the bottom strip (a toolbar with a clock) is left out when two screens are compared
SAME_PX = 20             # two screens are the same when at most this many pixels differ outside that strip

# Before the measured actions, on every desktop: a fixed window title and prompt. A terminal's title and prompt carry
# the host's name, and its title is set in a race with the window manager at start-up, so two fresh desktops can
# differ there before anything is done.
SETUP: list[Action] = [
    Action("click", x=300, y=200),
    Action("type", text="printf '\\033]0;terminal\\007'; PS1='$ '; clear\n"),
]

# (action, what it does). Coordinates fit ghcr.io/legatolabs/desktop at 1280x800: a terminal at the top left.
SCRIPT: list[tuple[Action, str]] = [
    (Action("click", x=300, y=200), "click the terminal"),
    (Action("type", text="echo hello\n"), "run a command"),
    (Action("type", text="seq 1 400\n"), "print 400 lines"),
    (Action("key", keys="ctrl+l"), "clear the terminal"),
    (Action("type", text="ls /usr/bin | head -20\n"), "list files"),
    (Action("right_click", x=900, y=600), "open the desktop menu"),
    (Action("key", keys="Escape"), "close the menu"),
    # in a subshell, so the shell prints no job number (it differs from run to run)
    (Action("type", text="(xterm -T second -geometry 60x12+700+300 -e env PS1='$ ' sh &)\n"), "open a second window"),
    (Action("click", x=860, y=380), "click the second window"),
    (Action("type", text="echo second window\n"), "type in it"),
    (Action("type", text="exit\n"), "close it"),
    (Action("click", x=300, y=200), "back to the first terminal"),
    (Action("type", text="clear\n"), "clear"),
    # two actions whose effect arrives over about a second, as a page load or an opening dialog does
    (Action("type", text="for i in 1 2 3 4 5 6 7 8; do echo step $i; sleep 0.12; done\n"),
     "a job that reports progress for a second"),
    (Action("double_click", x=40, y=66), "select a word"),
    (Action("click", x=300, y=300), "deselect"),
    (Action("type", text="for i in 1 2 3 4 5; do echo row $i; sleep 0.2; done\n"), "another, five lines over a second"),
    (Action("key", keys="ctrl+l"), "clear"),
    (Action("type", text="echo done\n"), "run another command"),
    # last, because a scripted replay cannot look before it acts: the next action would be typed into the command
    # while it still runs. An agent is given the screen, sees the command has not finished, and waits.
    (Action("type", text="sleep 1; echo slow\n"), "a command that prints after 1 s (the limit)"),
]


def differing_pixels(a: bytes, b: bytes) -> int:
    """How many pixels differ between two screenshots, leaving out the bottom toolbar strip (its clock ticks)."""
    from PIL import Image, ImageChops
    ia, ib = Image.open(io.BytesIO(a)).convert("RGB"), Image.open(io.BytesIO(b)).convert("RGB")
    if ia.size != ib.size:
        return ia.size[0] * ia.size[1]
    box = (0, 0, ia.size[0], max(1, ia.size[1] - TOOLBAR_PX))
    diff = ImageChops.difference(ia.crop(box), ib.crop(box)).convert("L")
    return sum(diff.histogram()[1:])


def run_once(make: Callable[[int, int], tuple[Any, Any]], fixed_sleep_s: float | None,
             script: list[tuple[Action, str]] = SCRIPT) -> list[dict]:
    """The script on one fresh desktop. fixed_sleep_s: sleep that long after every action; None: Legato's wait.
    One record an action: what it was, the seconds spent acting and waiting, and the screenshot afterwards."""
    from legato import providers
    handle, env = make(1280, 800)
    try:
        env.observe()
        for action in SETUP:                      # not measured: both runs start from the same screen
            env.act(action)
        env.fixed_wait_s = fixed_sleep_s
        out = []
        for action, what in script:
            t = time.monotonic()
            obs = env.act(action)
            total = time.monotonic() - t
            wait = float(env.last.get("settle_s") or 0.0)
            out.append({"action": action.describe().replace("\n", "\\n"), "what": what, "wait_s": wait,
                        "step_s": total, "capped": bool(env.last.get("capped")), "png": obs.screenshot})
        return out
    finally:
        providers.close(handle)


def compare(make: Callable[[int, int], tuple[Any, Any]], sleep_s: float = 2.0, repeat: int = 1,
            script: list[tuple[Action, str]] = SCRIPT, say: Callable[[str], None] = lambda s: None,
            shorter: tuple[float, ...] = ()) -> dict:
    """Run the script `repeat` times each way and compare. Returns the per-action rows and the totals. shorter:
    other fixed sleeps to run as well (0 for none at all), each compared with the screens the `sleep_s` run gave."""
    fixed_runs, settle_runs = [], []
    short_runs: dict[float, list] = {s: [] for s in shorter}
    for i in range(repeat):
        say(f"run {i + 1} of {repeat}: fixed {sleep_s:g} s sleep...")
        fixed_runs.append(run_once(make, sleep_s, script))
        for s in shorter:
            say(f"run {i + 1} of {repeat}: fixed {s:g} s sleep...")
            short_runs[s].append(run_once(make, s, script))
        say(f"run {i + 1} of {repeat}: Legato's wait...")
        settle_runs.append(run_once(make, None, script))
    rows = []
    for k, (action, what) in enumerate(script):
        fixed = [r[k] for r in fixed_runs]
        settle = [r[k] for r in settle_runs]
        diffs = [differing_pixels(f["png"], s["png"]) for f, s in zip(fixed, settle)]
        rows.append({"action": fixed[0]["action"], "what": what,
                     "fixed_wait_s": sum(f["wait_s"] for f in fixed) / repeat,
                     "settle_wait_s": sum(s["wait_s"] for s in settle) / repeat,
                     "hit_cap": sum(s["capped"] for s in settle),
                     "same_screen": sum(d <= SAME_PX for d in diffs), "of": repeat, "differing_pixels": max(diffs)})
    fixed_wait = sum(r["fixed_wait_s"] for r in rows)
    settle_wait = sum(r["settle_wait_s"] for r in rows)
    fixed_step = sum(x["step_s"] for run in fixed_runs for x in run) / repeat
    settle_step = sum(x["step_s"] for run in settle_runs for x in run) / repeat
    others = []
    for s, runs in short_runs.items():
        same = [sum(differing_pixels(f[k]["png"], r[k]["png"]) <= SAME_PX for f, r in zip(fixed_runs, runs))
                for k in range(len(script))]
        others.append({"sleep_s": s, "wait_s": sum(x["wait_s"] for run in runs for x in run) / repeat,
                       "total_s": sum(x["step_s"] for run in runs for x in run) / repeat,
                       "same_screens": sum(same), "same_by_action": same})
    return {"sleep_s": sleep_s, "repeat": repeat, "actions": len(script), "rows": rows, "shorter": others,
            "fixed_wait_s": fixed_wait, "settle_wait_s": settle_wait,
            "wait_ratio": settle_wait / fixed_wait if fixed_wait else None,
            "fixed_total_s": fixed_step, "settle_total_s": settle_step,
            "total_ratio": settle_step / fixed_step if fixed_step else None,
            "same_screens": sum(r["same_screen"] for r in rows), "screens": len(rows) * repeat}


def table(res: dict) -> str:
    """The comparison as text: a line an action, then the totals."""
    lines = [f"{'action':<44} {'fixed sleep':>11} {'Legato wait':>11}   same screen"]
    for r in res["rows"]:
        same = "yes" if r["same_screen"] == r["of"] else (
            "no" if res["repeat"] == 1 else f"{r['same_screen']} of {r['of']}")
        lines.append(f"{r['what'][:44]:<44} {r['fixed_wait_s']:>9.2f} s {r['settle_wait_s']:>9.2f} s   {same}")
    lines.append("")
    lines.append(f"waiting for the screen: {res['fixed_wait_s']:.1f} s with a fixed {res['sleep_s']:g} s sleep, "
                 f"{res['settle_wait_s']:.1f} s with Legato's wait ({res['wait_ratio']:.2f}x)")
    lines.append(f"all {res['actions']} actions, acting included: {res['fixed_total_s']:.1f} s and "
                 f"{res['settle_total_s']:.1f} s ({res['total_ratio']:.2f}x)")
    lines.append(f"the agent would be given the same screen after {res['same_screens']} of {res['screens']} actions")
    if res.get("shorter"):
        lines.append("")
        lines.append(f"a shorter fixed sleep, on the same script (screens compared with the {res['sleep_s']:g} s run):")
        for o in res["shorter"]:
            lines.append(f"  {o['sleep_s']:g} s sleep: {o['total_s']:.1f} s for all {res['actions']} actions, the same "
                         f"screen after {o['same_screens']} of {res['screens']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    from legato import config, providers
    ap = argparse.ArgumentParser(prog="legato bench wait", description=__doc__.split("\n\n")[0])
    ap.add_argument("--sleep", type=float, default=2.0, metavar="S",
                    help="the fixed sleep to compare with (default 2: Anthropic's reference loop; OSWorld uses 5)")
    ap.add_argument("--repeat", type=int, default=1, metavar="N", help="run the comparison N times and average")
    ap.add_argument("--shorter", type=float, nargs="*", default=[0.0, 0.5], metavar="S",
                    help="shorter fixed sleeps to run as well, to see what sleeping less does to the screens (default: "
                         "0 and 0.5; give none to skip them)")
    ap.add_argument("--desktop", "--sandbox", default="docker", metavar="WHERE",
                    help="docker (default), docker:IMAGE, e2b, or your own path/to/file.py:function. The script's "
                         "clicks fit ghcr.io/legatolabs/desktop at 1280x800")
    ap.add_argument("--json", action="store_true", help="print one JSON object instead of the table")
    a = ap.parse_args(argv)
    if a.repeat < 1 or a.sleep <= 0 or any(s < 0 or s >= a.sleep for s in a.shorter):
        ap.error("--repeat must be at least 1, --sleep above 0, and each --shorter sleep from 0 to below --sleep")
    try:
        desktop, _ = config.where(a.desktop)
        if desktop in ("screen", "background") or desktop == "vm" or desktop.startswith("vm:"):
            ap.error("legato bench wait types commands into a terminal: give it a throwaway desktop (docker, e2b, or "
                     "your own function), not your own screen")
        make = providers.e2b if desktop == "e2b" else providers.load(desktop)
    except (ValueError, ImportError, OSError) as e:
        ap.error(str(e))
    say = (lambda s: None) if a.json else (lambda s: print(s, file=sys.stderr, flush=True))
    try:
        res = compare(make, a.sleep, a.repeat, say=say, shorter=tuple(a.shorter))
    except (RuntimeError, OSError) as e:
        print(f"legato bench wait: {e}", file=sys.stderr)
        return 1
    if a.json:
        print(json.dumps(res))
    else:
        print(table(res))
    return 0

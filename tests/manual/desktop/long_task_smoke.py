"""The long-task scenario (tests/manual/desktop/long_task_scenario.py) on a real desktop, through the real point loop and a
scripted planner (run by .github/workflows/long-task-e2e.yml): two editor windows focused by title, values typed with
type_value and saved, a new instruction file that appears mid-run, an early done refused, the saved files checked
with check_strings. Screenshots go to ./long-task-shots.

    python tests/manual/desktop/long_task_smoke.py                    # this computer: Linux X11, Windows or macOS
    python tests/manual/desktop/long_task_smoke.py --sandbox docker   # a docker/desktop container

Linux and Docker: two xterm windows, each running a one-line editor (Return saves the line, ctrl+u clears it).
Windows: two Notepad windows. macOS: two TextEdit documents, and Finder on the inbox folder.

With LEGATO_E2E_MODEL set, the same task runs with that real model (legato.agent_for) instead of the script, and only
the outcome is checked. It calls a paid API: never set it in CI.
"""
from __future__ import annotations

import argparse
import os
import shlex
import subprocess
import sys
import tempfile
import threading
import time

import legato
from legato.agent import agent_for, guarded_shell
from legato.loop.delegate import Planner
from legato.loop.requirements import check_strings
from long_task_scenario import DEAL, TASK, UPDATE, Scripted, point_call, steps

SHEET, DECK = "legato-sheet", "legato-deck"
SHOTS = "long-task-shots"
EDITOR = "while IFS= read -r l; do printf '%s' \"$l\" > {f}; done"


class Desktop:
    """Where the files live and how to read and write them: this computer, or a container through its shell."""

    def __init__(self, sandbox: str | None):
        self.procs: list = []
        self.stop = None
        if sandbox == "docker":
            from legato import providers
            self.stop, self.env = providers.docker(1280, 800)
            self.dir, self.shell_env = "/home/user/long-task", self.env
            self.sh(f"mkdir -p {self.dir}/inbox")
            self.kind = "docker"
        else:
            self.env = legato.local(confirm=None)
            self.dir, self.shell_env = os.path.realpath(tempfile.mkdtemp(prefix="legato-long-")), None
            os.makedirs(os.path.join(self.dir, "inbox"))
            self.kind = {"win32": "windows", "darwin": "mac"}.get(sys.platform, "linux")

    def path(self, name: str) -> str:
        return (self.dir + "/" + name) if self.kind == "docker" else os.path.join(self.dir, *name.split("/"))

    def sh(self, cmd: str) -> str:
        return self.env.shell(cmd, 20)

    def read(self, name: str) -> str:
        if self.kind == "docker":
            out = self.sh(f"cat {shlex.quote(self.path(name))} 2>/dev/null")
            return out.rsplit("[exit", 1)[0] if "[exit 0]" in out else ""
        try:
            with open(self.path(name), encoding="utf-8-sig", errors="replace") as f:
                return f.read()
        except OSError:
            return ""

    def write(self, name: str, text: str) -> None:
        if self.kind == "docker":
            self.sh(f"printf '%s' {shlex.quote(text)} > {shlex.quote(self.path(name))}")
        else:
            with open(self.path(name), "w", encoding="utf-8") as f:
                f.write(text)

    def open_windows(self) -> None:
        """The two editors (and Finder on macOS), waiting until focus_window can see them."""
        for n in ("sheet.txt", "deck.txt"):
            self.write(n, "")
        if self.kind in ("linux", "docker"):
            for title, n in ((SHEET, "sheet.txt"), (DECK, "deck.txt")):
                x = 20 if title == SHEET else 640
                cmd = ["xterm", "-T", title, "-geometry", f"70x12+{x}+300", "-e", "sh", "-c",
                       EDITOR.format(f=shlex.quote(self.path(n)))]
                if self.kind == "docker":
                    self.sh(f"nohup {shlex.join(cmd)} >/dev/null 2>&1 &")
                else:
                    self.procs.append(subprocess.Popen(cmd))
        elif self.kind == "windows":
            for n in ("sheet.txt", "deck.txt"):
                os.replace(self.path(n), self.path(f"legato-{n}"))
                self.procs.append(subprocess.Popen(["notepad.exe", self.path(f"legato-{n}")]))
        else:
            for k in ("CorrectSpellingAutomatically", "SmartQuotes", "SmartDashes", "TextReplacement"):
                subprocess.run(["defaults", "write", "com.apple.TextEdit", k, "-bool", "false"], timeout=10)
            subprocess.run(["defaults", "write", "-g", "NSAutomaticSpellingCorrectionEnabled", "-bool", "false"],
                           timeout=10)
            for n in ("sheet.txt", "deck.txt"):
                os.replace(self.path(n), self.path(f"legato-{n}"))
                subprocess.run(["open", "-a", "TextEdit", self.path(f"legato-{n}")], timeout=20)
                time.sleep(2)
            subprocess.run(["open", self.path("inbox")], timeout=20)
        end = time.monotonic() + 30
        while time.monotonic() < end:
            out = self.env.focus_window("legato-no-such-window")
            if SHEET in out and DECK in out:
                print("open:", out)
                return
            time.sleep(0.5)
        raise AssertionError(f"the editor windows did not open: {out}")

    def saved(self, which: str) -> str:
        return f"legato-{which}.txt" if self.kind in ("windows", "mac") else f"{which}.txt"

    def close(self) -> None:
        for p in self.procs:
            p.kill()
        if self.kind == "mac":
            subprocess.run(["osascript", "-e", 'tell application "TextEdit" to quit saving no'], timeout=20)
        if self.stop:
            self.stop()
        else:
            self.env.close()


def script(d: Desktop) -> list[dict]:
    if d.kind == "windows":
        read, keys, sleep = (lambda p: f"Get-Content -Raw -LiteralPath '{p}'"), ("ctrl+a", "ctrl+s"), "Start-Sleep 30"
    else:
        read, sleep = (lambda p: f"cat {shlex.quote(p)}"), "sleep 30"
        keys = ("ctrl+u", "enter") if d.kind in ("linux", "docker") else ("ctrl+a", "ctrl+s")
    return steps(read=read, sheet=SHEET, deck=DECK, deal=d.path("inbox/deal.txt"), update=d.path("inbox/update.txt"),
                 sheet_file=d.path(d.saved("sheet")), deck_file=d.path(d.saved("deck")), save=[{"key": keys[1]}],
                 clear=[{"key": keys[0]}], sleep=sleep, inbox="Finder" if d.kind == "mac" else None)


def instruction_arrives(d: Desktop, done: threading.Event) -> None:
    """The new instruction file appears once the sheet holds the ticker, as a second email would."""
    while not done.wait(0.3):
        if "KSTL" in d.read(d.saved("sheet")):
            d.write("inbox/update.txt", UPDATE)
            print("the new instruction arrived")
            return


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sandbox", choices=["local", "docker"], default="local")
    args = ap.parse_args()
    os.makedirs(SHOTS, exist_ok=True)
    d = Desktop(args.sandbox if args.sandbox == "docker" else None)
    tag = d.kind
    done = threading.Event()
    try:
        d.write("inbox/deal.txt", DEAL)
        d.open_windows()
        open(f"{SHOTS}/{tag}-00-start.png", "wb").write(d.env.observe().screenshot)

        def on_step(turn, actions, timing):
            open(f"{SHOTS}/{tag}-{turn + 1:02d}.png", "wb").write(d.env.observe().screenshot)

        threading.Thread(target=instruction_arrives, args=(d, done), daemon=True).start()
        live = os.environ.get("LEGATO_E2E_MODEL")
        task = TASK.format(sheet=SHEET, deck=DECK, deal=d.path("inbox/deal.txt"), update=d.path("inbox/update.txt"))
        task += f" Save the line in {SHEET} to {d.path(d.saved('sheet'))} and the one in {DECK} to " \
                f"{d.path(d.saved('deck'))}."
        if live:
            h = agent_for(d.env, model=live)
        else:
            planner = Scripted([point_call(s) for s in script(d)])
            h = legato.Harness("pointer", "http://x/v1", planner=Planner("planner", "http://x/v1", client=planner,
                                                                         style="point"),
                               coords="pixels", model_size=None, tools=[guarded_shell(d.shell_env, None)])
            h.client = Scripted([])
        res = h.run(task, d.env, max_steps=60 if live else 20, on_step=on_step)
        open(f"{SHOTS}/{tag}-99-end.png", "wb").write(d.env.observe().screenshot)
        print(res.report())
        print("answer:", res.answer)
        print("stats:", res.stats)
        sheet, deck = d.read(d.saved("sheet")), d.read(d.saved("deck"))
        print(f"saved: sheet {sheet!r}, deck {deck!r}")
        assert res.done, res.error
        assert check_strings(sheet, ["KSTL", "42.10"])["missing"] == [], sheet
        assert check_strings(deck, ["KSTL", "42.10", "Gull Partners"])["missing"] == [], deck
        assert "41.60" not in deck and "41.50" not in sheet + deck
        if live:
            return
        reqs = {r["id"]: r["status"] for r in res.requirements}
        assert reqs == {"R1": "verified", "R2": "verified", "R-watch": "verified", "R3": "verified"}, reqs
        assert res.refused_done == 1 and res.stats["shell_timeouts"] == 1, (res.refused_done, res.stats)
        sent = planner.texts()
        assert any("41.60" in s and "close to but not" in s for s in sent), "no near-miss warning"
        assert any("done was refused" in s for s in sent)
        assert "R3 verified:" in res.answer
    finally:
        done.set()
        d.close()
    print("long-task smoke passed:", tag)


if __name__ == "__main__":
    main()

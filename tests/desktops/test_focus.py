"""Window focus on Windows and Linux: picking the window, user32, PowerShell and xdotool, all mocked."""
import ctypes
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import legato  # noqa: E402
from legato.desktops import focus  # noqa: E402
from legato.desktops import winread
from legato.loop.requirements import check_strings  # noqa: E402

WINDOWS = [(1, "report.txt - Notepad", "notepad"), (2, "notes.txt - Notepad", "notepad"),
           (3, "Book1 - Excel", "excel"), (4, "", "explorer")]


def test_pick_prefers_the_same_title_then_a_part_of_it_then_the_app():
    assert focus.pick(WINDOWS, "notes.txt - notepad")[0] == 2
    assert focus.pick(WINDOWS, "report.txt")[0] == 1
    assert focus.pick(WINDOWS, "EXCEL.EXE")[0] == 3
    assert focus.pick(WINDOWS, "explorer") is None           # untitled windows are not offered
    assert focus.pick(WINDOWS, "  ") is None
    assert focus.not_found("Word", WINDOWS) == \
        "not found: Word; open windows: report.txt - Notepad, notes.txt - Notepad, Book1 - Excel"


class User32:
    """user32 and kernel32 for WINDOWS: the foreground window only changes while attached to its thread."""

    def __init__(self, refuse_unattached: bool = True, iconic: tuple = ()):
        self.fg, self.attached, self.calls, self.iconic = 3, False, [], set(iconic)
        self.refuse = refuse_unattached
        self.titles = {h: t for h, t, _ in WINDOWS}

    def EnumWindows(self, proc, _lparam):
        for h in self.titles:
            proc(h, 0)

    def IsWindowVisible(self, h): return True
    def GetWindowTextLengthW(self, h): return len(self.titles[h])
    def GetWindowTextW(self, h, buf, n): buf.value = self.titles[h][:n - 1]

    def GetWindowThreadProcessId(self, h, pid):
        if pid is not None:
            pid._obj.value = h
        return 100 + h

    def OpenProcess(self, access, inherit, pid): return pid
    def CloseHandle(self, h): pass

    def QueryFullProcessImageNameW(self, h, flags, path, size):
        path.value = "C:\\Windows\\" + {1: "notepad", 2: "notepad", 3: "EXCEL", 4: "explorer"}[h] + ".exe"
        return 1

    def GetCurrentThreadId(self): return 7
    def IsIconic(self, h): return h in self.iconic

    def ShowWindow(self, h, cmd):
        self.calls.append(("ShowWindow", h, cmd))
        self.iconic.discard(h)

    def AttachThreadInput(self, a, b, on):
        self.calls.append(("Attach", a, b, on))
        self.attached = bool(on)
        return 1

    def BringWindowToTop(self, h): pass
    def keybd_event(self, *a): self.calls.append(("key",) + a)
    def GetForegroundWindow(self): return self.fg

    def SetForegroundWindow(self, h):
        if self.attached or not self.refuse:
            self.fg = h
        return 1


def test_win32_restores_a_minimised_window_and_attaches_to_the_foreground_thread():
    u = User32(iconic=(2,))
    assert focus.win32("notes.txt", u, u) == "focused notes.txt - Notepad"
    assert u.fg == 2
    assert ("ShowWindow", 2, 9) in u.calls
    assert ("Attach", 7, 103, True) in u.calls and ("Attach", 7, 103, False) in u.calls
    assert not [c for c in u.calls if c[0] == "key"]         # no Alt tap needed
    assert not u.attached


def test_win32_says_which_windows_are_open_when_none_matches_and_when_windows_refuses():
    u = User32()
    assert focus.win32("Word", u, u).startswith("not found: Word; open windows: report.txt - Notepad")
    u.SetForegroundWindow = lambda h: 0
    assert focus.win32("report", u, u).startswith("could not bring report.txt - Notepad to the front")
    assert [c for c in u.calls if c[0] == "key"]             # the Alt tap was tried


def test_win32_list_reads_titles_and_process_names():
    u = User32()
    assert focus.win32_windows(u, u)[:3] == [(1, "report.txt - Notepad", "notepad"), (2, "notes.txt - Notepad", "notepad"),
                                             (3, "Book1 - Excel", "excel")]


def test_powershell_script_is_bounded_quotes_the_title_and_reads_the_answer():
    sent = []

    def shell(cmd, timeout_s):
        sent.append((cmd, timeout_s))
        return "focused\tnotes.txt - Notepad\r\nW\treport.txt - Notepad\r\nW\tnotes.txt - Notepad\r\n[exit 0]"

    assert focus.powershell(shell, "it’s notes") == "focused notes.txt - Notepad"
    cmd, timeout_s = sent[0]
    assert timeout_s <= 10 and '"' not in cmd and "$q = 'it’’s notes'" in cmd
    focus.powershell(shell, 'say "hi"')
    assert '"' not in sent[1][0] and "$q = ('say '+[char]34+'hi'+[char]34+'')" in sent[1][0]
    assert focus.powershell(lambda c, t: "none\nW\tBook1 - Excel\n[exit 0]", "Word") == \
        "not found: Word; open windows: Book1 - Excel"
    assert focus.powershell(lambda c, t: "failed\tBook1 - Excel\nW\tBook1 - Excel\n", "excel").startswith(
        "could not bring Book1 - Excel to the front")
    assert focus.powershell(lambda c, t: "[exit timeout after 10 s]", "x") == \
        "focus_window failed: [exit timeout after 10 s]"


def test_attach_with_powershell_gives_a_shell_and_focus():
    env = legato.attach(screenshot=lambda: b"", execute=lambda a: None,
                        powershell=lambda c, t: "focused\tBook1 - Excel\n[exit 0]")
    assert env.shell("x", 1.0) == "focused\tBook1 - Excel\n[exit 0]"
    assert env.focus_window("excel") == "focused Book1 - Excel"


class Xdo:
    """A desktop's sh with xdotool: two xterms and a Firefox window."""

    def __init__(self, active: str | None = None):
        self.sent, self.active = [], active
        self.wins = {"11": ("one - xterm", "XTerm"), "12": ("two - xterm", "XTerm"), "13": ("Mozilla Firefox", "firefox")}

    def __call__(self, cmd):
        self.sent.append(cmd)
        if "getwindowname" in cmd:
            q = cmd.split("--class ")[1].split(" 2>")[0].strip("'^$").lower()
            return "".join(f"W\t{w}\t{t}\n" for w, (t, _) in self.wins.items()) + \
                "".join(f"C\t{w}\n" for w, (_, c) in self.wins.items() if q == c.lower())
        w = cmd.split(";")[0].split("=")[1]
        return f"F\t{self.active or w}\n"


def test_x11_picks_by_title_or_class_and_activates_with_fallbacks():
    run = Xdo()
    assert focus.x11(run, "two") == "focused two - xterm"
    assert "windowactivate --sync $w" in run.sent[1] and "wmctrl -i -a" in run.sent[1] and run.sent[1].startswith("w=12;")
    assert focus.x11(run, "firefox") == "focused Mozilla Firefox"
    assert focus.x11(run, "a.b") .startswith("not found: a.b; open windows: one - xterm")
    assert "--class '^a\\.b$'" in run.sent[-1]               # the whole name, as a literal
    assert focus.x11(Xdo(active="11"), "two").startswith("could not bring two - xterm to the front")


def test_shell_env_focus_runs_xdotool_on_the_desktop():
    run = Xdo()
    env = legato.attach(shell=lambda c: "" if "getwindowname" not in c and "F\\t" not in c else run(c.split("; ", 1)[1]),
                        blink_off=False)
    assert env.focus_window("one") == "focused one - xterm"


def test_e2b_focus_uses_its_command_runner():
    run = Xdo()
    env = legato.desktops.env.E2BEnv.__new__(legato.desktops.env.E2BEnv)
    env.sb = SimpleNamespace(commands=SimpleNamespace(run=lambda c, timeout: SimpleNamespace(stdout=run(c))))
    assert env.focus_window("firefox") == "focused Mozilla Firefox"


def rows(*r):
    return "\n".join("\t".join(map(str, x)) for x in r) + "\n[exit 0]"


def test_winread_text_is_plain_names_and_values_for_check_strings():
    sent = []
    raw = rows(("#window", "deal.txt - Notepad"), (0, "Edit", "f", "Text Editor", r"Ticker KSTL\nTotal 1,250"),
               (0, "Edit", "p", "Password", "secret"))
    out = winread.text(lambda c, t: sent.append((c, t)) or raw, window="deal.txt")
    assert out.splitlines() == ["deal.txt - Notepad", "Text Editor", "Ticker KSTL", "Total 1,250"]
    assert sent[0][1] <= 10 and "$want = 'deal.txt'" in sent[0][0] and '"' not in sent[0][0]
    assert check_strings(out, ["KSTL", "1,250"])["present"] == ["KSTL", "1,250"]
    assert "$want = ''" in winread.script()
    with pytest.raises(LookupError):
        winread.text(lambda c, t: "#nowindow\n[exit 0]", window="Word")


def test_local_focus_on_linux_uses_xdotool(monkeypatch):
    local = sys.modules["legato.desktops.local"]
    from legato.desktops.oses import x11 as oses_x11
    run = Xdo()
    monkeypatch.setattr(oses_x11, "_sh", run)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("DISPLAY", ":9")
    env = local.LocalEnv.__new__(local.LocalEnv)
    assert env.focus_window("two") == "focused two - xterm"
    monkeypatch.delenv("DISPLAY")
    assert env.focus_window("two") == "focus_window is not available on this desktop"


@pytest.mark.skipif(not (shutil.which("Xvfb") and shutil.which("xdotool") and shutil.which("xmessage")),
                    reason="needs Xvfb, xdotool and xmessage")
def test_x11_focus_on_a_real_x_server():
    disp = ":87"
    xvfb = subprocess.Popen(["Xvfb", disp, "-screen", "0", "800x600x24", "-nolisten", "tcp"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    env = dict(os.environ, DISPLAY=disp)
    apps = []
    try:
        time.sleep(1)
        for name in ("alpha", "beta"):
            apps.append(subprocess.Popen(["xmessage", "-name", name, "-title", f"{name} window", name], env=env))
        run = lambda c: subprocess.run(["sh", "-c", c], capture_output=True, text=True, env=env, timeout=10).stdout  # noqa: E731
        for _ in range(50):
            if "beta window" in run(focus.LIST_X11.format(q="x")):
                break
            time.sleep(0.1)
        for name in ("alpha", "beta", "alpha"):
            assert focus.x11(run, f"{name} window") == f"focused {name} window"
            assert run("xdotool getwindowfocus getwindowname").strip() == f"{name} window"
        assert focus.x11(run, "gamma").startswith("not found: gamma; open windows: ")
    finally:
        for p in apps + [xvfb]:
            p.kill()

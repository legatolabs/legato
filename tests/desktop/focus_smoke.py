"""focus_window on a real desktop (run by .github/workflows/local-desktop.yml): Windows (two Notepad windows, through
user32 and through PowerShell) and Linux under Xvfb (two xmessage windows). Saves screenshots to ./local-shots."""
import os
import subprocess
import sys
import tempfile
import time

import legato
from legato import winread
from legato.requirements import check_strings
from legato.tools import local_shell

os.makedirs("local-shots", exist_ok=True)


def wait_for(names, timeout_s=20.0):
    end = time.monotonic() + timeout_s
    while time.monotonic() < end:
        out = env.focus_window("legato-no-such-window")
        if all(n in out for n in names):
            return out
        time.sleep(0.5)
    raise AssertionError(f"windows did not open: {out}")


def check(title, front):
    out = env.focus_window(title)
    time.sleep(0.3)
    print(f"focus_window({title!r}) -> {out}; front: {front()!r}")
    assert out.startswith("focused ") and title.lower() in out.lower(), out
    assert title.lower() in front().lower(), f"front window is {front()!r}, not {title!r}"


env = legato.local()
procs = []
try:
    if sys.platform == "win32":
        import ctypes
        user32 = ctypes.windll.user32

        def front():
            h = user32.GetForegroundWindow()
            buf = ctypes.create_unicode_buffer(512)
            user32.GetWindowTextW(h, buf, 512)
            return buf.value

        folder = tempfile.mkdtemp()
        names = []
        for name, body in (("legato-alpha", "alpha KSTL 1,250"), ("legato-beta", "beta Gull")):
            path = os.path.join(folder, name + ".txt")
            open(path, "w").write(body)
            procs.append(subprocess.Popen(["notepad.exe", path]))
            names.append(name)
        print(wait_for(names))
        for name in names + names[:1]:
            check(name, front)
            open(f"local-shots/focus-{name}.png", "wb").write(env.observe().screenshot)
        assert env.focus_window("xmessage").startswith("focused legato-"), "by class"
        if "0x" in subprocess.run(["xprop", "-root", "_NET_CLIENT_LIST"], capture_output=True, text=True).stdout:
            subprocess.run(["xdotool", "search", "--name", "legato-beta", "windowminimize"], timeout=5)
            time.sleep(0.5)
            check("legato-beta", front)                  # a window manager's minimised window comes back
        text = winread.text(local_shell)
        print("foreground text:", text.replace("\n", " | ")[:300])
        found = check_strings(text, ["KSTL", "1,250", "KSTR"])
        assert found["present"] == ["KSTL", "1,250"], found
        assert "Gull" in winread.text(local_shell, window="legato-beta")
        ps = legato.attach(screenshot=lambda: b"", execute=lambda a: None, powershell=local_shell)
        for name in ("legato-beta", "legato-alpha"):
            out = ps.focus_window(name)
            time.sleep(0.3)
            print(f"powershell focus_window({name!r}) -> {out}; front: {front()!r}")
            assert out.startswith("focused ") and name in front(), out
        assert ps.focus_window("no such window").startswith("not found: no such window; open windows: ")
    else:
        def front():
            return subprocess.run(["xdotool", "getwindowfocus", "getwindowname"], capture_output=True,
                                  text=True).stdout.strip()

        for name in ("alpha", "beta"):
            procs.append(subprocess.Popen(["xmessage", "-name", name, "-title", f"legato-{name}", name]))
        names = ["legato-alpha", "legato-beta"]
        print(wait_for(names))
        for name in names + names[:1]:
            check(name, front)
            open(f"local-shots/focus-{name}.png", "wb").write(env.observe().screenshot)
        assert env.focus_window("xmessage").startswith("focused legato-"), "by class"
        if "0x" in subprocess.run(["xprop", "-root", "_NET_CLIENT_LIST"], capture_output=True, text=True).stdout:
            subprocess.run(["xdotool", "search", "--name", "legato-beta", "windowminimize"], timeout=5)
            time.sleep(0.5)
            check("legato-beta", front)                  # a window manager's minimised window comes back
    assert env.focus_window("no such window").startswith("not found: no such window; open windows: ")
finally:
    for p in procs:
        p.kill()
    env.close()
print("ok")

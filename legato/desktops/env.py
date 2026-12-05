"""Attach legato to the sandbox you already use.

    env = legato.attach(e2b_sandbox)       # E2B Desktop
    obs = env.observe()                    # Obs(screenshot=PNG bytes, width, height)
    obs = env.act(action)                  # execute, settle, return the next screen

On E2B, `act` makes one remote call. A small helper uploaded into the sandbox runs the action as a single xdotool
chain, then polls the local framebuffer until the screen is quiet (milliseconds per grab instead of a network round
trip). This avoids the SDK's slow paths: a synced mouse move that can stall ~15 s when the pointer is already in
place, 75 ms gaps between typed chunks, and one remote call per primitive. If the helper cannot run, it falls back
to the SDK's own calls and client-side settle.

Any Linux sandbox where you can run a shell command (Docker, SSH, Daytona, Modal, your own VMs):
`legato.attach(shell=run)`, where `run(cmd)` runs a shell command in the sandbox and returns its stdout. The same helper
then runs inside it, so each action is one call. The sandbox needs an X display, python3, xdotool and scrot.

Anything else: `legato.attach(screenshot=fn, execute=fn)`. `fn(action)` performs an Action; legato settles
client-side from the screenshot function.
"""
from __future__ import annotations

import base64
import functools
import gzip
import hashlib
import io
import json
import os
import shlex
import struct
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator

from legato.desktops import focus
from legato.actions import Action
from legato.safety import Stopped
from legato.desktops.settle import LOCAL_RULES, Waiter, _ScreenSample, digest, rule_kind
from legato.tools import _stdout, wrap_command

class DesktopError(RuntimeError):
    """A desktop failed: it could not take a screenshot or run an action (a window that can't be captured, a sandbox
    that went away). A RuntimeError, so code that caught that before still does."""


class DesktopStartError(DesktopError):
    """A desktop could not be opened: an app that is not installed, Docker not running, no screen to capture."""


HELPER_PATH = "/tmp/legato_step.py"
HELPER = r'''
import hashlib, json, os, shutil, subprocess, sys, tempfile, time
spec = json.loads(sys.argv[1])
XWD = shutil.which("xwd")
def grab_png():
    directory = "/dev/shm" if os.access("/dev/shm", os.W_OK) else None
    with tempfile.TemporaryDirectory(dir=directory) as folder:
        path = os.path.join(folder, "screen.png")
        capture = subprocess.run(["scrot", "-o", path], capture_output=True)
        if capture.returncode:
            raise OSError(capture.stderr.decode(errors="replace").strip()[:200] or "scrot failed")
        with open(path, "rb") as stream:
            frame = stream.read()
        if not frame.startswith(b"\x89PNG\r\n\x1a\n"):
            raise OSError("scrot returned no PNG image")
        return frame

def grab():
    if XWD:
        result = subprocess.run([XWD, "-root", "-silent"], capture_output=True)
        if result.returncode == 0 and len(result.stdout) >= 100:
            import struct
            h = struct.unpack(">25I", result.stdout[:100])
            pixels = result.stdout[h[0] + h[19] * 12:]  # omit the header and colormap
            if pixels:
                return hashlib.blake2b(pixels, digest_size=8).digest()
    return hashlib.blake2b(grab_png(), digest_size=8).digest()
t0 = time.monotonic()
for cmd in spec["cmds"]:
    subprocess.run(cmd, capture_output=True)
if spec.get("sleep"):
    time.sleep(spec["sleep"])
t1 = time.monotonic()
r = spec["rule"]
# A zero-cap request asks only for an action or a fresh screenshot. No pair of frames can be compared.
last = grab() if r["cap"] > 0 else None
t_change = time.monotonic(); same = 1; capped = False; grabs = int(last is not None)
while True:
    if time.monotonic() - t1 >= r["cap"]:
        capped = True
        break
    time.sleep(r["poll"])
    d = grab(); grabs += 1; now = time.monotonic()
    if d != last:
        last, t_change, same = d, now, 1
    else:
        same += 1
    if now - t1 >= r["floor"] and now - t_change >= r["quiet"] and same >= r["min_same"]:
        break
res = {"act_s": t1 - t0, "settle_s": time.monotonic() - t1, "capped": capped, "grabs": grabs}
if spec.get("shot"):   # return the settled frame in the same call: one round trip per action
    import base64
    try:
        res["png"] = base64.b64encode(grab_png()).decode()
    except OSError as e:
        res["capture_error"] = str(e)
print(json.dumps(res))
'''


# The native helper (native/legato-step, Rust): the same JSON in and out as HELPER, ~200 ms faster per action. Release
# wheels carry it for x86_64 and aarch64 in legato/bin. LEGATO_HELPER_BIN names another build; LEGATO_HELPER=python
# keeps the Python helper. A sandbox where it can't run (no binary for its CPU, /tmp mounted noexec) uses HELPER.
NATIVE_DIR = Path(__file__).resolve().parents[1] / "bin"
ELF_MACHINE = {0x3E: "x86_64", 0xB7: "aarch64"}
UPLOAD_CHUNK = 64_000      # base64 characters per shell call: well under Linux's 128 KiB limit on one argument
PROBE = {"cmds": [], "rule": {**LOCAL_RULES["default"], "cap": 0.2, "floor": 0, "quiet": 0}}


@functools.lru_cache(maxsize=None)
def _read_native(path: str) -> bytes | None:
    try:
        return Path(path).read_bytes()
    except OSError:
        return None


def native_helper(arch: str) -> bytes | None:
    """The legato-step binary for a sandbox whose `uname -m` is `arch`, or None to use the Python helper."""
    if os.environ.get("LEGATO_HELPER", "").lower() == "python":
        return None
    arch = {"amd64": "x86_64", "arm64": "aarch64"}.get(arch.strip(), arch.strip())
    paths = [os.environ["LEGATO_HELPER_BIN"]] if os.environ.get("LEGATO_HELPER_BIN") else []
    for p in paths + [str(NATIVE_DIR / f"legato-step-{arch}")]:
        b = _read_native(p)
        if b and b[:4] == b"\x7fELF" and ELF_MACHINE.get(int.from_bytes(b[18:20], "little")) == arch:
            return b
    return None


def native_available() -> bool:
    """Whether any native helper could be used, so sandboxes without one skip the extra round trip."""
    if os.environ.get("LEGATO_HELPER", "").lower() == "python":
        return False
    return bool(os.environ.get("LEGATO_HELPER_BIN")) or any(NATIVE_DIR.glob("legato-step-*"))


SLOW_HELPER_NOTE = ("legato: this install has no native helper (a git checkout has none; release wheels carry it), so "
                    "each action on this desktop runs about 0.1-0.6 s slower. `pip install legatolabs` gets it, or build "
                    "it with native/build.sh. LEGATO_HELPER=python keeps the Python helper without this note.")
_slow_noted = False


def note_slow_helper() -> None:
    """Say once, on stderr, that actions use the Python helper because this install has no native one."""
    global _slow_noted
    if _slow_noted or native_available() or os.environ.get("LEGATO_HELPER", "").lower() == "python":
        return
    _slow_noted = True
    print(SLOW_HELPER_NOTE, file=sys.stderr)


def native_path(b: bytes) -> str:
    return f"/tmp/legato-step-{hashlib.sha256(b).hexdigest()[:12]}"


def install_native(run: Callable[[str], Any], put: Callable[[str, bytes], Any] | None = None) -> str | None:
    """Put the native helper in a sandbox and check that it runs there. `run(cmd)` runs a shell command and returns
    its stdout; `put(path, data)` writes a file, if the sandbox can (else the binary goes up in base64 chunks).
    Returns the helper's path, or None when the Python helper should be used. Never raises."""
    if not native_available():
        return None
    try:
        lines = _stdout(run("uname -m; for p in /tmp/legato-step-*; do [ -x \"$p\" ] && echo \"$p\"; done; true"))
        lines = lines.split()
        b = native_helper(lines[0]) if lines else None
        if b is None:
            return None
        path = native_path(b)
        probe = f"{path} {shlex.quote(json.dumps(PROBE))}"
        if path not in lines[1:]:
            tmp = f"{path}.{os.getpid()}"
            if put is not None:
                put(tmp, b)
                fin = f"chmod +x {tmp}"
            else:
                z = base64.b64encode(gzip.compress(b, 6)).decode()
                for i in range(0, len(z), UPLOAD_CHUNK):
                    run(f"printf %s '{z[i:i + UPLOAD_CHUNK]}' {'>' if i == 0 else '>>'} {tmp}.b64")
                fin = f"base64 -d {tmp}.b64 | gunzip > {tmp} && rm -f {tmp}.b64 && chmod +x {tmp}"
            probe = f"{fin} && mv -f {tmp} {path} && {probe}; rm -f {tmp} {tmp}.b64"
        out = _stdout(run(probe + "; true"))
        return path if '"impl":"rust"' in out.replace(" ", "") and '"settle_s"' in out else None
    except Exception:  # noqa: BLE001 - any failure means the Python helper
        return None


@dataclass
class Obs:
    screenshot: bytes
    width: int
    height: int
    t: float = field(default_factory=time.monotonic)


@contextmanager
def awake_for_run(env: Env) -> Iterator[None]:
    """Keep the desktop's computer awake for one run (Env.keep_awake). Each run holds its own request, so runs that
    overlap release only their own. A failure here never stops or fails the run: it is printed on stderr."""
    hook = getattr(env, "keep_awake", None)
    release = hook() if callable(hook) else None
    try:
        yield
    finally:
        if release is not None:
            try:
                release()
            except Exception as error:  # preserve the task result if the OS fails during cleanup
                print(f"legato: could not release the keep-awake request: {error}", file=sys.stderr)


def png_size(b: bytes) -> tuple[int, int]:
    if b[:8] == b"\x89PNG\r\n\x1a\n":
        return struct.unpack(">II", b[16:24])
    try:   # JPEG or anything else: decode the header with Pillow if present
        import io

        from PIL import Image
        return Image.open(io.BytesIO(b)).size
    except Exception:  # noqa: BLE001
        return (1024, 768)


_decoded: tuple = (None, None)      # (the capture, its pixels): the latest one decoded


def decoded(png: bytes) -> Any:
    """A capture's pixels as a loaded PIL image, decoded once: the Mac app's turn thumbnail and the screenshot the
    harness sends are made from the same capture, one after the other. Treat it as read-only (convert and resize
    return new images)."""
    global _decoded
    from PIL import Image
    last, im = _decoded
    if last is png:
        return im
    im = Image.open(io.BytesIO(png))
    im.load()
    _decoded = (png, im) if type(png) is bytes else (None, None)        # bytes can't change under it
    return im


def resize_png(png: bytes, size: tuple[int, int]) -> bytes:
    from PIL import Image
    if png_size(png) == tuple(size):
        return png
    im = decoded(png)
    buf = io.BytesIO()
    (im if im.mode == "RGB" else im.convert("RGB")).resize(size, Image.LANCZOS).save(buf, format="PNG")
    return buf.getvalue()


TYPE_DELAY_MS = 3


CONTROL_KEYS = {"\t": "Tab", "\n": "Return", "\r": "Return"}
CONTROL_PAUSE_S = "0.08"


def type_cmds(text: str) -> list[list[str]]:
    """Plain runs are typed fast; Tab and Return become separate key presses followed by a short pause. Apps move
    focus on them (a spreadsheet changes cell), and keys sent during the move are lost: at 3 ms per key a Calc
    demo dropped one of two Tabs and filled the wrong column."""
    cmds, buf = [], ""
    for ch in text:
        if ch in CONTROL_KEYS:
            if buf:
                cmds.append(["xdotool", "type", "--delay", str(TYPE_DELAY_MS), "--", buf])
                buf = ""
            cmds.append(["xdotool", "key", CONTROL_KEYS[ch]])
            cmds.append(["sleep", CONTROL_PAUSE_S])
        else:
            buf += ch
    if buf:
        cmds.append(["xdotool", "type", "--delay", str(TYPE_DELAY_MS), "--", buf])
    return cmds


def xdotool_cmds(a: Action) -> tuple[list[list[str]], float]:
    """The xdotool argv chain for an action, and an extra sleep (for wait)."""
    x, y = str(a.x), str(a.y)
    t = a.type
    if t == "click":
        held = (a.keys or "").split("+") if a.keys else []
        return [["xdotool", *[w for k in held for w in ("keydown", k)], "mousemove", x, y, "click", "1",
                 *[w for k in reversed(held) for w in ("keyup", k)]]], 0.0
    if t == "double_click":
        return [["xdotool", "mousemove", x, y, "click", "--repeat", "2", "--delay", "60", "1"]], 0.0
    if t == "triple_click":                                   # selects a line or a whole field
        return [["xdotool", "mousemove", x, y, "click", "--repeat", "3", "--delay", "60", "1"]], 0.0
    if t == "right_click":
        return [["xdotool", "mousemove", x, y, "click", "3"]], 0.0
    if t == "type":
        return type_cmds(a.text or ""), 0.0
    if t == "key":
        return [["xdotool", "key", "--delay", "20", *((a.keys or "").split())]], 0.0
    if t == "scroll":
        btn = {"up": "4", "down": "5", "left": "6", "right": "7"}.get(a.direction or "down", "5")
        pre = ["mousemove", x, y] if a.x is not None else []
        return [["xdotool", *pre, "click", "--repeat", str(a.amount or 3), "--delay", "30", btn]], 0.0
    if t == "drag":
        return [["xdotool", "mousemove", x, y, "mousedown", "1", "sleep", "0.05", "mousemove", str(a.x2), str(a.y2),
                 "sleep", "0.05", "mouseup", "1"]], 0.0
    if t == "wait":
        return [], 1.0
    return [], 0.0


class Env:
    """An attached sandbox. `last` holds the timing of the latest act: act_s, settle_s, obs_s. With `fixed_wait_s` it
    sleeps that long after every action instead of waiting for the screen (to reproduce a fixed-sleep loop).
    `shell(cmd, timeout_s) -> output` runs a command on the desktop's computer, for `legato.tools.bash`; None when the
    desktop has no shell."""

    shell: Callable[[str, float], str] | None = None

    def __init__(self, screenshot: Callable[[], bytes], execute: Callable[[Action], Any] | None = None,
                 step: Callable[[Action], dict] | None = None, fixed_wait_s: float | None = None):
        self._shot, self._execute, self._step = screenshot, execute, step
        self.fixed_wait_s = fixed_wait_s
        self.waiter = Waiter(self._screen_sample)
        self.last: dict = {}

    def _screen_sample(self) -> _ScreenSample:
        """Keep the full frame alongside its settle key so act can return the frame it just waited for."""
        frame = self._shot()
        return _ScreenSample(frame, digest(frame))

    def focus_window(self, title: str) -> str:
        """Bring the window whose title or app name is `title` to the front: "focused <name>", or "not found:
        <title>; open windows: <list>". Desktops that can do it override this."""
        return "focus_window is not available on this desktop"

    def foreground(self) -> str | None:
        """The app or window title in front, for RunResult.stats["per_app_s"]; None where the desktop can't tell."""
        return None

    def keep_awake(self) -> Callable[[], None] | None:
        """Ask the computer under this desktop not to sleep while a run uses it, and return how to let it sleep again;
        None when there is nothing to ask (a sandbox sleeps on its own schedule). LocalEnv asks this computer's OS."""
        return None

    def observe(self) -> Obs:
        t = time.monotonic()
        b = self._shot()
        w, h = png_size(b)
        self.last = {"obs_s": time.monotonic() - t}
        return Obs(b, w, h)

    def act(self, action: Action, *, settle: bool = True) -> Obs:
        """Dispatch once and return a fresh observation. A direct input provider can skip the visual settle
        for a moving scene. The first capture after dispatch can precede the application's next paint."""
        if action.done:
            return self.observe()
        if not settle:
            if self._step is not None or self._execute is None:
                raise DesktopError("Immediate observation requires a direct input provider")
            if action.type == "wait":
                raise DesktopError("Immediate observation needs an input action")
            start = time.monotonic()
            self._execute(action)
            elapsed = time.monotonic() - start
            try:
                obs = self.observe()
            except Stopped:
                raise
            except Exception as exc:
                raise DesktopError(f"Input was sent. The next screenshot failed ({exc}). "
                                   "Inspect the desktop before sending more input.") from exc
            self.last = {**self.last, "act_s": elapsed, "settle_s": 0.0}
            return obs
        timing = {}
        if self.fixed_wait_s is not None:
            t = time.monotonic()
            self._execute(action)
            timing["act_s"] = time.monotonic() - t
            time.sleep(self.fixed_wait_s)
            timing["settle_s"] = self.fixed_wait_s
        elif self._step is not None:
            timing = self._step(action) or {}
        else:
            self.waiter.prime()     # with background=True, before the first action: what moves on its own
            t = time.monotonic()
            self._execute(action)
            timing["act_s"] = time.monotonic() - t
            t = time.monotonic()
            sample = self.waiter.settle(rule_kind(action.type))
            # A custom observe() may crop or redact the captured frame before returning it.
            if isinstance(sample, _ScreenSample) and getattr(self.observe, "__func__", None) is Env.observe:
                self._pending_png = sample.png
            timing["settle_s"] = time.monotonic() - t
            if self.waiter.background and self.waiter.last:
                timing["wait"] = dict(self.waiter.last)
        png = getattr(self, "_pending_png", None)
        self._pending_png = None
        if png:                     # the step or the waiter already captured the settled frame
            w, h = png_size(png)
            obs = Obs(png, w, h)
            self.last = {**timing, "obs_s": 0.0}
            return obs
        obs = self.observe()
        self.last = {**timing, **self.last}
        return obs


class E2BEnv(Env):
    def __init__(self, sb, blink_off: bool = True, fixed_wait_s: float | None = None):
        self.sb = sb
        self.helper = False
        self.helper_cmd = f"python3 {HELPER_PATH}"
        try:
            if blink_off:   # a blinking caret makes every frame differ: no settle could ever finish
                sb.commands.run("xfconf-query -c xsettings -p /Net/CursorBlink -n -t bool -s false || true; "
                                "gsettings set org.gnome.desktop.interface cursor-blink false 2>/dev/null || true",
                                timeout=20)
            native = install_native(lambda c: sb.commands.run(c, timeout=60).stdout,
                                    lambda p, d: sb.files.write(p, d))
            if native:
                self.helper_cmd, self.helper = native, True
            else:
                note_slow_helper()
                sb.files.write(HELPER_PATH, HELPER)
                r = sb.commands.run(f"{self.helper_cmd} " + shlex.quote(json.dumps(PROBE)), timeout=20)
                self.helper = '"settle_s"' in (r.stdout or "")
        except Exception:  # noqa: BLE001 - fall back to the SDK's calls
            self.helper = False
        super().__init__(self._screenshot, self._sdk_execute, self._helper_step if self.helper else None,
                         fixed_wait_s=fixed_wait_s)

    def shell(self, cmd: str, timeout_s: float = 30.0) -> str:
        r = self.sb.commands.run(wrap_command(cmd, timeout_s), timeout=timeout_s + 15)
        return (r.stdout or "") + (r.stderr or "")

    def focus_window(self, title: str) -> str:
        return focus.x11(lambda c: self.sb.commands.run(c, timeout=focus.FOCUS_TIMEOUT_S).stdout or "", title)

    def _screenshot(self) -> bytes:
        b = self.sb.screenshot()
        return bytes(b) if not isinstance(b, (bytes, bytearray)) else bytes(b)

    def _helper_step(self, a: Action) -> dict:
        cmds, extra = xdotool_cmds(a)
        rule = LOCAL_RULES.get(rule_kind(a.type)) or LOCAL_RULES["default"]
        t = time.monotonic()
        r = self.sb.commands.run(f"{self.helper_cmd} " + shlex.quote(json.dumps(
            {"cmds": cmds, "sleep": extra, "rule": rule, "shot": True})), timeout=30)
        rtt = time.monotonic() - t
        try:
            out = json.loads((r.stdout or "").strip().splitlines()[-1])
        except (ValueError, IndexError):
            out = {}
        # wall time of the call is what the agent waits; split it as the helper measured
        settle = float(out.get("settle_s", 0.0))
        self._pending_png = base64.b64decode(out["png"]) if out.get("png") else None
        return {"act_s": rtt - settle, "settle_s": settle, "capped": out.get("capped"), "helper": True,
                "impl": out.get("impl", "python")}

    def _sdk_execute(self, a: Action) -> None:
        sb, t = self.sb, a.type
        if t == "triple_click":                       # the SDK has no triple click: one xdotool call keeps the timing
            sb.commands.run(f"xdotool mousemove {a.x} {a.y} click --repeat 3 --delay 60 1")
        elif t == "click" and a.keys:                 # a click with a key held: one xdotool call
            sb.commands.run(" ".join(xdotool_cmds(a)[0][0]))
        elif t in ("click", "double_click", "right_click"):
            sb.commands.run(f"xdotool mousemove {a.x} {a.y}")   # no --sync: never stalls on an unmoved pointer
            {"click": sb.left_click, "double_click": sb.double_click, "right_click": sb.right_click}[t]()
        elif t == "type":   # Tab/Return as separate keys with a pause, as in type_cmds: apps drop keys during a focus move
            buf = ""
            for ch in (a.text or "") + "\0":
                if ch in CONTROL_KEYS or ch == "\0":
                    if buf:
                        sb.write(buf)
                        buf = ""
                    if ch in CONTROL_KEYS:
                        sb.commands.run(f"xdotool key {CONTROL_KEYS[ch]}")
                        time.sleep(float(CONTROL_PAUSE_S))
                else:
                    buf += ch
        elif t == "key":
            sb.commands.run("xdotool key " + " ".join(shlex.quote(k) for k in (a.keys or "").split()))
        elif t == "scroll":
            if a.x is not None:
                sb.commands.run(f"xdotool mousemove {a.x} {a.y}")
            sb.scroll("up" if a.direction == "up" else "down", a.amount or 3)
        elif t == "drag":
            sb.drag((a.x, a.y), (a.x2, a.y2))
        elif t == "wait":
            time.sleep(1.0)


class PowerShellEnv(Env):
    """A Windows desktop reached through `screenshot` and `execute`, whose `powershell(cmd, timeout_s) -> output` runs
    PowerShell there: the agent's shell, window focus, and `legato.winread`."""

    def __init__(self, screenshot: Callable[[], bytes], execute: Callable[[Action], Any],
                 powershell: Callable[[str, float], str], fixed_wait_s: float | None = None):
        super().__init__(screenshot, execute, fixed_wait_s=fixed_wait_s)
        self.shell = powershell

    def focus_window(self, title: str) -> str:
        return focus.powershell(self.shell, title)


class ShellEnv(Env):
    """Any Linux sandbox with an X display where `run(cmd) -> stdout` runs a shell command: Legato installs its helper
    there, and each action is then one call that acts, waits for the screen and returns the screenshot."""

    PRE = "export DISPLAY=${DISPLAY:-:0}; "

    def __init__(self, run: Callable[[str], Any], blink_off: bool = True, fixed_wait_s: float | None = None):
        self.run = run
        if blink_off:
            run(self.PRE + "xfconf-query -c xsettings -p /Net/CursorBlink -n -t bool -s false 2>/dev/null || true; "
                "gsettings set org.gnome.desktop.interface cursor-blink false 2>/dev/null || true")
        native = install_native(lambda c: run(self.PRE + c))
        if native:
            self.helper_cmd = native
        else:
            note_slow_helper()
            run(f"echo {base64.b64encode(HELPER.encode()).decode()} | base64 -d > {HELPER_PATH}")
            self.helper_cmd = f"python3 {HELPER_PATH}"
        super().__init__(self._screenshot, self._execute_only, self._helper_step, fixed_wait_s=fixed_wait_s)

    def _call(self, spec: dict) -> dict:
        out = _stdout(self.run(self.PRE + f"{self.helper_cmd} " + shlex.quote(json.dumps(spec))))
        try:
            return json.loads(out.strip().splitlines()[-1])
        except (ValueError, IndexError):
            raise DesktopError("Legato's helper did not answer from the sandbox; it needs an X display and xdotool "
                               "(and python3 and scrot where the native helper can't run). "
                               f"Output: {out[-300:]!r}") from None

    def shell(self, cmd: str, timeout_s: float = 30.0) -> str:
        return _stdout(self.run(self.PRE + wrap_command(cmd, timeout_s)))

    def focus_window(self, title: str) -> str:
        return focus.x11(lambda c: _stdout(self.run(self.PRE + c)), title)

    def _screenshot(self) -> bytes:
        out = self._call({"cmds": [], "rule": {**LOCAL_RULES["default"], "cap": 0}, "shot": True})
        if not out.get("png"):
            reason = out.get("capture_error") or "no frame from the display or scrot"
            raise DesktopError(f"Could not capture the sandbox screen: {reason}")
        return base64.b64decode(out["png"])

    def _execute_only(self, a: Action) -> None:          # for fixed_wait_s: act, no wait
        cmds, extra = xdotool_cmds(a)
        self._call({"cmds": cmds, "sleep": extra, "rule": {**LOCAL_RULES["default"], "cap": 0}})

    def _helper_step(self, a: Action) -> dict:
        cmds, extra = xdotool_cmds(a)
        rule = LOCAL_RULES.get(rule_kind(a.type)) or LOCAL_RULES["default"]
        t = time.monotonic()
        out = self._call({"cmds": cmds, "sleep": extra, "rule": rule, "shot": True})
        rtt = time.monotonic() - t
        settle = float(out.get("settle_s", 0.0))
        self._pending_png = base64.b64decode(out["png"]) if out.get("png") else None
        return {"act_s": rtt - settle, "settle_s": settle, "capped": out.get("capped"), "helper": True,
                "impl": out.get("impl", "python")}


def attach(sandbox=None, *, shell: Callable[[str], Any] | None = None, screenshot: Callable[[], bytes] | None = None,
           execute: Callable[[Action], Any] | None = None, blink_off: bool = True,
           fixed_wait_s: float | None = None, powershell: Callable[[str, float], str] | None = None) -> Env:
    """Attach to a sandbox:
    - `attach(e2b_sandbox)`: an E2B Desktop.
    - `attach(shell=run)`: any Linux sandbox with an X display, where `run(cmd)` runs a shell command and returns
      stdout (Docker, SSH, Daytona, Modal, your own VMs). It needs python3, xdotool and scrot.
    - `attach(screenshot=fn, execute=fn)`: anything else. On Windows, add `powershell=run`, where `run(cmd, timeout_s)`
      runs PowerShell there, for the shell tool and window focus.
    `fixed_wait_s` replaces the wait for the screen with a fixed sleep after each action (Anthropic's reference loop
    sleeps 2.0 s). For this computer's own screen, use `legato.local()`."""
    if sandbox is not None and hasattr(sandbox, "commands") and hasattr(sandbox, "screenshot"):
        return E2BEnv(sandbox, blink_off=blink_off, fixed_wait_s=fixed_wait_s)
    if shell is not None:
        return ShellEnv(shell, blink_off=blink_off, fixed_wait_s=fixed_wait_s)
    if screenshot is None or execute is None:
        raise TypeError("attach(e2b_sandbox), attach(shell=run) or attach(screenshot=fn, execute=fn)")
    if powershell is not None:
        return PowerShellEnv(screenshot, execute, powershell, fixed_wait_s=fixed_wait_s)
    return Env(screenshot, execute, fixed_wait_s=fixed_wait_s)

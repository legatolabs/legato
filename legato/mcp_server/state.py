"""The server's open desktops (`Desktops`), and what the tools do to one: record, capture, read its window or a
file on its computer, and ask before a risky command on this computer."""
from __future__ import annotations

import logging
import re
import shlex
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

from legato import providers, safety
from legato.desktops import winread
from legato.desktops.background import BackgroundEnv
from legato.desktops.env import Env, Obs, PowerShellEnv
from legato.desktops.local import LocalEnv
from legato.mcp_server.base import Image, ToolError, to_image
from legato.mcp_server.consent import Consent
from legato.mcp_server.tasks import MAX_RUNNING, Tasks
from legato.safety import shell_risk
from legato.tools import local_shell


def ask_first(env: Any, command: str) -> None:
    """On this computer, a risky command runs only with the yes of the desktop's confirm: under `legato mcp`
    nobody can answer, so it is refused unless the server was started with --yes. Other desktops run it."""
    if not isinstance(env, LocalEnv):
        return
    why = shell_risk(command)
    confirm = getattr(env, "confirm", None)
    if why and confirm is not None and not confirm(f"run this command, which {why}: {command}"):
        raise ToolError(f"Not run: this command {why}, and risky commands are refused here, since nobody at this "
                        "computer can be asked. Ask the user: they can allow them by starting `legato mcp --yes`.")


def windows_screen(env: Any) -> bool:
    """Is `env` this computer's own screen, on Windows? (Its shell is then PowerShell, with UI Automation.)"""
    return sys.platform == "win32" and getattr(env, "shell", None) is local_shell


_RUNS = re.compile(r"<([wa]:rPr)\b[^>]*(?<!/)>.*?</\1>|<[wa]:rPr\b[^>]*/>|</?(?:w:r|w:t|a:r|a:t|text:span)(?:\s[^>]*)?/?>",
                   re.S)     # a styled run's own tags: a word split into runs reads as one word


def file_text(data: bytes) -> str:
    """A file's text: an Office or OpenDocument file's XML text with the tags taken out, else the bytes decoded."""
    import html
    import io
    import zipfile
    if data[:2] == b"PK":
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                parts = sorted(n for n in z.namelist() if n.endswith(".xml") and not n.startswith(("[", "_rels")))
                return "\n".join(html.unescape(re.sub(r"<[^>]+>", " ", re.sub(_RUNS, "", z.read(n).decode(
                    "utf-8", "replace")))) for n in parts)
        except zipfile.BadZipFile:
            pass
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16", "replace")
    return data.decode("utf-8", "replace")


class Desktops:
    """The server's open desktops, shared by the tool groups: each one's state (its env, the latest frame and its
    number, the lock that publishes it), the ones still starting, and how a tool records, captures and reads one."""

    def __init__(self, factory: Callable[[tuple[int, int]], tuple[Any, Env]], record: str | None, image_format: str,
                 background: Callable[[str], Env] | None, allowed_apps: tuple[str, ...] | None,
                 cloud: Callable[[tuple[int, int]], tuple[Any, Env]] | None = None,
                 max_tasks: int | None = MAX_RUNNING, here: str | None = None):
        self.factory, self.record, self.image_format = factory, record, image_format
        self.cloud = cloud or factory               # where desktop_run_task(cloud=True) gets a fresh desktop
        self.background, self.allowed_apps = background, allowed_apps
        self.tasks = Tasks(max_tasks)           # desktop_run_task(wait=False)'s, which close_left stops
        self.consent = Consent(here)            # the person's yes, once a cloud task failed
        self.configured: dict[str, str] = {}        # with allowed_apps: each name given -> its bundle id
        self.allowed: dict[str, str] = {}           # the allowed bundle ids, casefolded -> as given
        self.default_app: str | None = None
        self.desks: dict[str, dict] = {}
        self.starting: dict[int, Any] = {}          # started desktops whose desktop_open has not returned yet
        self.releasing = threading.Lock()           # held while closing what is left, and while a desktop moves into desks

    def keep(self, did: str, event: str, png: bytes | Path | None, *, state: dict | None = None, **detail: Any) -> None:
        if not self.record:
            return
        import json
        d = self.desks[did] if state is None else state
        d["n"] = d.get("n", 0) + 1
        folder = Path(self.record) / did
        folder.mkdir(parents=True, exist_ok=True)
        name = f"{d['n']:04d}-{event}.png"
        if isinstance(png, Path):
            png.replace(folder / name)            # the harness already wrote the exact frame for this turn
        elif png:
            (folder / name).write_bytes(png)
        with open(folder / "log.jsonl", "a") as f:
            f.write(json.dumps({"t": round(time.time() - d["opened"], 3), "step": d["n"], "event": event,
                                "screenshot": name if png else None, **detail}) + "\n")

    def publish_frame(self, d: dict, obs: Obs) -> None:
        # The caller holds the desktop's frame lock. A provider can reuse the same bytes across captures.
        d["wh"], d["png"] = (obs.width, obs.height), obs.screenshot
        d["frame_number"] = d.get("frame_number", 0) + 1

    def capture(self, d: dict) -> bytes:
        obs = d["env"].observe()
        with d["frame_lock"]:
            self.publish_frame(d, obs)
        return obs.screenshot

    def shot(self, d: dict) -> Image:
        return to_image(self.capture(d), self.image_format, desktop=d)

    def get(self, desktop_id: str) -> dict:
        if desktop_id not in self.desks:
            raise ToolError(f"no open desktop {desktop_id!r}; open one with desktop_open")
        return self.desks[desktop_id]

    def read_text(self, d: dict, max_chars: int, timeout_s: float = 20.0, *, include_points: bool = False) -> str:
        env = d["env"]
        reader = getattr(env, "read", None)
        if include_points:
            if isinstance(env, BackgroundEnv):
                return env.read(max_chars=max_chars, include_points=True)
            raise ToolError("include_points requires a macOS background window; omit it for this desktop")
        if callable(reader):
            return reader(max_chars=max_chars)
        if windows_screen(env):
            return winread.read(env.shell, max_chars, timeout_s=timeout_s)
        raise ToolError("desktop_read needs a reader for this desktop. Built-in readers support background mode on a Mac "
                        "(the window's Accessibility tree) and a Windows screen (the foreground window's UI Automation "
                        "tree). A custom desktop can implement read(max_chars=...). Use desktop_screenshot to see it.")

    def read_file(self, d: dict, path: str) -> str:
        import base64
        env = d["env"]
        run = getattr(env, "shell", None)
        if self.allowed_apps is not None or not callable(run):
            raise ToolError("desktop_verify(file=...) needs the desktop's shell, which this desktop does not have; "
                            "verify the window's text instead")
        if safety.rules._PRIVATE_DATA.search(path):               # a private file asks first, as desktop_shell would
            ask_first(env, f"cat {shlex.quote(path)}")
        if windows_screen(env) or isinstance(env, PowerShellEnv):     # the path goes in as Base64, so no quote in it can end the string
            p = base64.b64encode(path.encode()).decode()
            cmd = ("[Convert]::ToBase64String([IO.File]::ReadAllBytes("
                   f"[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{p}'))))")
        else:
            cmd = f"base64 < {shlex.quote(path)} | tr -d '\\n'"
        out = str(run(cmd, 30.0)).strip()
        m = re.search(r"\[exit ([^\]]*)\]$", out)
        if m:
            out = out[:m.start()].strip()
        try:
            if m and m.group(1) != "0":
                raise ValueError
            return file_text(base64.b64decode(out, validate=True))
        except ValueError:
            raise ToolError(f"could not read {path}: {out[:300]}") from None

    def take(self, did: str) -> dict | None:
        d = self.desks.get(did)
        if d is not None:
            with d["frame_lock"]:
                if self.desks.get(did) is d:
                    return self.desks.pop(did)
        return None

    def close_left(self) -> None:
        for t in self.tasks.running():
            t.cancel.set()
        with self.releasing:                     # a second caller (atexit after a signal) waits for the first to finish
            left = [(did, d["sb"]) for did in list(self.desks) if (d := self.take(did)) is not None]
            left += [("(opening)", sb) for key in list(self.starting) if (sb := self.starting.pop(key, None)) is not None]
            for did, sb in left:
                try:
                    providers.close(sb)
                except Exception:  # continue releasing other desktops if a provider fails
                    logging.getLogger(__name__).exception("Could not release desktop %s", did)

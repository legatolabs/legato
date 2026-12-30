"""The engine process: `legato app-engine` (python -m legato app-engine) answers the Mac app's messages, one run
at a time, and tests a model for the app's settings."""
from __future__ import annotations

import io
import json
import os
import sys
import threading

from legato._version import __version__
from legato.app_engine.link import Link
from legato.app_engine.run import Run
from legato.claude_code import login_status, make_client, sign_in, using
from legato.model import PolicyConfig, PolicyError


def _test_png() -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), (220, 30, 30)).save(buf, "PNG")
    return buf.getvalue()


def test_connection(msg: dict) -> dict:
    """One small vision call: does the endpoint answer, does the model take images, and how long a turn takes."""
    import base64
    try:
        client = make_client(PolicyConfig(base_url=msg["base_url"], model=msg["model"], api_key=msg.get("api_key") or "",
                                          timeout_s=30.0, retries=0, logprobs=False, token_ids=False))
        img = "data:image/png;base64," + base64.b64encode(_test_png()).decode()
        with using(client):
            rec = client.chat([{"role": "user", "content": [
                {"type": "text", "text": "What colour is this image? Answer with one word."},
                {"type": "image_url", "image_url": {"url": img}}]}], max_tokens=128, temperature=0.0)
        reply = (rec.get("content") or "").strip()
        return {"ok": True, "reply": reply[:80], "seconds": round(rec.get("s", 0.0), 2),
                "sees_images": reply.casefold().strip(" .!\"'") == "red"}
    except (PolicyError, KeyError, ValueError) as e:
        return {"ok": False, "error": str(e)[:300]}


class Engine:
    def __init__(self, link: Link, env_factory=None):
        self.link, self.env_factory = link, env_factory
        self.run: Run | None = None
        self.thread: threading.Thread | None = None
        self.signing_in: threading.Event | None = None      # set to end the Claude sign-in that is under way

    def claude(self, do: str) -> None:
        """The app's Claude Code login: tell it the state, start the sign-in, or cancel it."""
        if do == "cancel":
            if self.signing_in:
                self.signing_in.set()
        elif do == "sign_in":
            if self.signing_in:                 # pressed again, say after closing the browser's page: start over
                self.signing_in.set()
            mine = self.signing_in = threading.Event()

            def tell(**now) -> None:
                if self.signing_in is mine:
                    self.link.event("claude", **now)

            def go() -> None:
                tell(state="signing_in", plan="", error="")
                now = sign_in(mine, lambda url: tell(state="signing_in", plan="", error="", url=url))
                tell(**now)
                if self.signing_in is mine:
                    self.signing_in = None
            threading.Thread(target=go).start()
        elif not self.signing_in:
            threading.Thread(target=lambda: self.link.event("claude", **login_status()), daemon=True).start()

    def handle(self, msg: dict) -> None:
        t = msg.get("type")
        if t == "reply":
            self.link.reply(msg)
        elif t == "run":
            if self.thread and self.thread.is_alive():
                self.link.event("finished", id=msg.get("id"), status="error", error="a task is already running",
                                steps=0, wall_s=0, usage={}, message="")
                return
            self.link.stopping = False
            self.run = Run(self.link, msg, self.env_factory)
            self.thread = threading.Thread(target=self.run, daemon=True)
            self.thread.start()
        elif t == "stop":
            if self.run:
                self.run.stopping = True
                self.link.stop()           # release a handoff even if the client only sent the stop command
        elif t == "amend":
            if self.run and self.thread and self.thread.is_alive() and msg.get("id") in (None, self.run.id):
                self.run.amend(msg.get("text") or "")
        elif t == "claude":
            self.claude(msg.get("do") or "status")
        elif t == "test":
            threading.Thread(target=lambda: self.link.event("test_result", test_id=msg.get("test_id"), **test_connection(msg)), daemon=True).start()

    def serve(self) -> int:
        size = None
        try:
            import pyautogui
            size = list(pyautogui.size())
        except Exception:  # noqa: BLE001
            pass
        self.link.send({"type": "ready", "version": __version__, "pid": os.getpid(), "screen": size})
        for line in self.link.inp:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                print(f"legato app-engine: not JSON: {line[:200]}", file=sys.stderr)
                continue
            self.handle(msg)
        # the app has gone: stop any run where it stands and release whatever it waits on
        if self.run:
            self.run.stopping = True
        if self.signing_in:
            self.signing_in.set()
        self.link.close()
        if self.thread:
            self.thread.join(5.0)
        return 0


def main(argv=None) -> int:
    link = Link()
    os.dup2(2, 1)                               # stray prints, from Python or C, must not corrupt the protocol
    sys.stdout = sys.stderr
    return Engine(link).serve()

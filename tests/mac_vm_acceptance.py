"""Drive two disposable native apps in a macOS VM while the operator types on the host.

On the host, open a new empty saved .txt in TextEdit. Run this script with
--mac-vm SSH_ALIAS --foreground-document PATH. Read the marker, focus the
empty document, and wait for the bell. Type the marker by hand at about two
characters per second, without Return. Keep TextEdit focused until the test ends.
Use a dedicated, logged-in VM with an unlocked guest desktop and no other user
input. Install the same Legato version in both environments. The host observer needs
Accessibility and Screen Recording. No models or host virtual displays are used.
"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import secrets
import shlex
import sys
import time
from uuid import UUID


# Send the fixture on stdin rather than installing it in the guest. Leave stdin
# open until cleanup so the supervising process knows when the operator disconnects.
_BOOTSTRAP = """from legato.mac_vm import verify_guest
import json, pathlib, runpy, sys, tempfile
verify_guest()
with tempfile.TemporaryDirectory(prefix='legato-drag-') as folder:
    fixture = pathlib.Path(folder) / 'apps.py'
    fixture.write_text(json.loads(sys.stdin.buffer.readline()), encoding='utf-8')
    sys.argv[0] = str(fixture)
    runpy.run_path(str(fixture), run_name='__main__')
"""


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


class Witness:
    def __init__(self, stream, token, control=None):
        self.stream = stream
        self.token = token
        self.apps = {}
        self.control = control
        self.boot_id = None
        self._challenge = None
        self._released = False

    async def event(self):
        line = await asyncio.wait_for(self.stream.readline(), timeout=15)
        require(line, "Guest fixture closed before reporting its result")
        message = json.loads(line)
        require(message.get("token") == self.token and message.get("role") in ("source", "target")
                and type(message.get("pid")) is int and message["pid"] > 0, "Unexpected guest fixture message")
        return message

    async def ready(self, width, height):
        while len(self.apps) < 2:
            message = await self.event()
            role = message["role"]
            require(message.get("event") == "ready" and role not in self.apps, "Expected two fresh fixture windows")
            require((message.get("width"), message.get("height")) == (width, height)
                    and type(message.get("x")) is int and 0 < message["x"] < width
                    and type(message.get("y")) is int and 0 < message["y"] < height,
                    "Fixture points must be inside the guest's captured primary screen")
            self.apps[role] = message
        s, t = self.apps["source"], self.apps["target"]
        require(s["pid"] != t["pid"] and s["x"] < t["x"], "Expected distinct guest apps side by side")
        if self.control is not None:
            try:
                source_boot, target_boot = (UUID(app["boot_id"]) for app in (s, t))
            except (AttributeError, KeyError, TypeError, ValueError):
                raise RuntimeError("Missing or invalid guest boot session ID") from None
            require(source_boot.int != 0 and source_boot == target_boot,
                    "Fixture windows must belong to the same identifiable guest boot")
            self.boot_id = str(source_boot)

    async def expect(self, role, event):
        message = await self.event()
        require(message["role"] == role and message["pid"] == self.apps[role]["pid"]
                and message.get("event") == event, f"Missing guest {role} event {event}")
        if self.control is not None and event == "shortcut_entered":
            challenge = message.get("challenge")
            require(self._challenge is None and isinstance(challenge, str) and len(challenge) == 32
                    and all(c in "0123456789abcdef" for c in challenge), "Invalid guest shortcut challenge")
            self._challenge = challenge
        if self.control is not None and event == "command_j_after_drop":
            require(self._released and message.get("challenge") == self._challenge,
                    "Guest shortcut completed without its matching release")

    async def release_shortcut(self):
        require(self.control is not None and self._challenge is not None and not self._released,
                "No entered guest shortcut is awaiting release")
        self._released = True
        self.control.write(f"release {self.token} {self._challenge}\n".encode("ascii"))
        await asyncio.wait_for(self.control.drain(), 5)


@asynccontextmanager
async def fixture(alias, *, hold_shortcut=False):
    from legato.mac_vm import ssh_command

    token = secrets.token_hex(16)
    remote = 'exec "$HOME/.legato-vm/bin/python" -I -u -c ' + shlex.quote(_BOOTSTRAP) + " " + token
    if hold_shortcut:
        remote += " --hold-shortcut"
    proc = await asyncio.create_subprocess_exec(*ssh_command(alias, remote),
                                                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
    try:
        code = Path(__file__).with_name("mac_vm_acceptance_apps.py").read_text(encoding="utf-8")
        proc.stdin.write((json.dumps(code) + "\n").encode())
        await proc.stdin.drain()
        yield Witness(proc.stdout, token, proc.stdin if hold_shortcut else None)
    finally:
        preceding = sys.exc_info()[1]
        proc.stdin.close()
        try:
            try:
                await asyncio.wait_for(proc.wait(), 10)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                raise RuntimeError("Guest fixture did not confirm shutdown") from None
            require(proc.returncode == 0, f"Guest fixture exited with code {proc.returncode}")
        except Exception as cleanup_error:
            if preceding is None:
                raise
            print(f"Fixture cleanup also failed: {cleanup_error}", file=sys.stderr)


async def call(worker, tool, **arguments):
    reply = await worker.call(tool, **arguments)
    require(not reply.is_error, f"{tool} failed: {reply.text[:250]}")
    return reply


class HostTyping:
    def __init__(self, source, marker):
        self.source = source
        self.marker = marker
        self.samples = 0
        self.max_gap = 0.
        self.previous = None
        self.problem = None
        self.during = set()
        self.start_keys = None

    def sample(self):
        if self.problem:
            raise self.problem
        now = time.monotonic()
        if self.previous is not None:
            self.max_gap = max(self.max_gap, now - self.previous)
        self.previous = now
        self.samples += 1
        length = self.source.field_length()  # also verifies the exact host document has focus
        require(length <= len(self.marker), "Unexpected input in host document")
        return length

    async def poll(self):
        while True:
            await asyncio.sleep(.04)
            try:
                self.sample()
            except Exception as exc:
                self.problem = exc
                return

    async def wait_for(self, predicate, message):
        deadline = time.monotonic() + 30
        while not predicate(self.sample()):
            require(time.monotonic() < deadline, message)
            await asyncio.sleep(.04)

    async def act(self, worker, desktop, action, **args):
        before = self.sample()
        keys_before = self.source.key_downs()
        await call(worker, "desktop_act", desktop_id=desktop, action=action, **args)
        if self.sample() > before and self.source.key_downs() > keys_before:
            self.during.add(action)

    def result(self):
        keys = self.source.key_downs() - self.start_keys
        require(self.source.has_marker(self.marker) and keys == len(self.marker),
                "Host marker or physical key-down count did not match")
        require(self.during.intersection({"drag", "key"}),
                "Host typing did not advance during a guest drag or shortcut request")
        require(self.max_gap <= .5, "Host focus samples stalled for over half a second")
        return dict(host_focus_samples=self.samples, host_max_sample_gap_s=round(self.max_gap, 3),
                    host_marker_characters=len(self.marker), host_hid_key_downs=keys,
                    host_typing_during_guest_requests=sorted(self.during))


async def exercise(worker, alias, source, marker):
    opened = (await call(worker, "desktop_open")).structured or {}
    desktop = opened.get("desktop_id")
    require(desktop and not opened.get("start_error"), "Expected an open guest desktop")
    try:
        async with fixture(alias) as guest:
            await guest.ready(opened["width"], opened["height"])
            host = HostTyping(source, marker)
            require(host.sample() == 0, "The dedicated host document must still be empty")
            host.start_keys = source.key_downs()
            monitor = asyncio.create_task(host.poll())
            try:
                print("\a", end="", flush=True)
                await host.wait_for(lambda n: n > 0, "Human typing did not begin")
                s, t = guest.apps["source"], guest.apps["target"]
                await host.act(worker, desktop, "drag", x=s["x"], y=s["y"], end_x=t["x"], end_y=t["y"])
                await guest.expect("source", "left_mouse_dragged")
                await guest.expect("target", "received_drop")
                await host.act(worker, desktop, "click", x=t["x"], y=t["y"])
                # A short drag can finish between two keystrokes. Send additional real
                # shortcuts while the operator is typing, checking the target's native
                # menu callback each time. A stalled operator still has a bounded run.
                for _ in range(12):
                    await host.act(worker, desktop, "key", keys="super+j")
                    await guest.expect("target", "command_j_after_drop")
                    if host.during.intersection({"key", "drag"}) or host.sample() == len(marker):
                        break
                await host.wait_for(lambda n: n == len(marker), "Host marker was incomplete")
                return {**host.result(), "guest_source_pid": s["pid"], "guest_target_pid": t["pid"],
                        "held_drag_received": True, "command_j_received_after_drop": True}
            finally:
                monitor.cancel()
                await asyncio.gather(monitor, return_exceptions=True)
    finally:
        preceding = sys.exc_info()[1]
        try:
            await call(worker, "desktop_close", desktop_id=desktop)
        except Exception as cleanup_error:
            if preceding is None:
                raise
            print(f"Closing the guest desktop also failed: {cleanup_error}", file=sys.stderr)


async def run(args):
    from seat_overlap_client import client
    from seat_overlap_monitor import _MacSource

    marker = f"{secrets.randbelow(10**10):010d}"
    print(f"At the bell, type {marker} slowly, with no Return. Focus the blank TextEdit file now.",
          flush=True)
    async with client(sys.executable, ["-m", "legato", "mcp", "--mac-vm", args.mac_vm],
                      env={k: os.environ[k] for k in ("SSH_AUTH_SOCK",) if k in os.environ}, timeout=30) as worker:
        await asyncio.sleep(8)
        source = _MacSource(args.foreground_document)
        return await exercise(worker, args.mac_vm, source, marker)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--mac-vm", required=True, metavar="SSH_ALIAS")
    parser.add_argument("--foreground-document", required=True, type=Path)
    args = parser.parse_args()
    if sys.platform != "darwin":
        parser.error("Run the live check on the Mac hosting the guest")
    print(json.dumps(asyncio.run(run(args)), indent=2))


if __name__ == "__main__":
    main()

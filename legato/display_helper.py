"""The display helper: one small process that holds this Mac's Legato virtual displays.

A virtual display stays connected only while the process that made it lives, and connecting or removing one changes
the whole Mac's screen layout. So the displays are held here, outside the Legato processes that use them, and
outlive them. A process leases a display for each desktop it opens. When it closes the desktop, exits or crashes,
the lease ends and the display stays connected for whoever asks next. The helper does nothing else: the windows,
screenshots and input belong to the process that holds the lease (legato.virtual_display).

    python -m legato.display_helper status     # the displays, and which process holds each
    python -m legato.display_helper release    # disconnect the displays no desktop holds

The first desktop starts the helper. It exits by itself once it has no display and no client.

Clients talk to it over a Unix socket, one JSON object a line. A client keeps its connection open for as long as it
holds leases: the connection closing is how the helper learns that the client went.
"""
from __future__ import annotations

import json
import os
import secrets
import sys
import threading
import time
from pathlib import Path
from typing import Any

from legato.env import DesktopError, DesktopStartError

PROTOCOL = 1
_COMMAND = [sys.executable, "-m", "legato.display_helper"]      # how a client starts the helper
_LOST = ("The display helper stopped or restarted, so this desktop's display is gone. Close the desktop and open "
         "another.")


class LeaseLost(DesktopError):
    """A display lease from a helper that has stopped or restarted. Its display went with that helper."""


def socket_path() -> Path:
    from legato.background import _windows_dir
    return _windows_dir().parent / "displays.sock"


def display_bounds(display_id: int) -> tuple[float, float, float, float] | None:
    """Where display `display_id` is, in screen points: (x, y, width, height). None unless it is connected as an
    extended screen. Any process can ask, not only the one that made the display."""
    import Quartz as q
    if not q.CGDisplayIsActive(display_id) or q.CGDisplayIsMain(display_id) or q.CGDisplayIsInMirrorSet(display_id):
        return None
    r = q.CGDisplayBounds(display_id)
    return (r.origin.x, r.origin.y, r.size.width, r.size.height)


class _Display:
    """Retaining the CGVirtualDisplay keeps the screen connected to WindowServer."""
    def __init__(self, width: int, height: int):
        import dispatch
        import objc

        from legato.background import _pump
        try:
            descriptor = objc.lookUpClass("CGVirtualDisplayDescriptor").new()
            display_type = objc.lookUpClass("CGVirtualDisplay")
            mode_type = objc.lookUpClass("CGVirtualDisplayMode")
            settings = objc.lookUpClass("CGVirtualDisplaySettings").new()
        except objc.nosuchclass_error as e:
            raise DesktopStartError("This version of macOS lacks CGVirtualDisplay support") from e
        serial = secrets.randbelow(0x7ffffffe) + 1
        descriptor.setName_(f"Legato {serial:x}")
        descriptor.setVendorID_(0xF0F0)
        descriptor.setProductID_(1)
        descriptor.setSerialNum_(serial)
        if descriptor.respondsToSelector_("setSerialNumber:"):
            descriptor.setSerialNumber_(serial)
        descriptor.setMaxPixelsWide_(width)
        descriptor.setMaxPixelsHigh_(height)
        descriptor.setSizeInMillimeters_((width * 25.4 / 96, height * 25.4 / 96))
        descriptor.setRedPrimary_((0.64, 0.33))
        descriptor.setGreenPrimary_((0.30, 0.60))
        descriptor.setBluePrimary_((0.15, 0.06))
        descriptor.setWhitePoint_((0.3127, 0.3290))
        descriptor.setQueue_(dispatch.dispatch_get_global_queue(0, 0))
        self.handle = display_type.alloc().initWithDescriptor_(descriptor)
        mode = mode_type.alloc().initWithWidth_height_refreshRate_(width, height, 60.0)
        settings.setModes_([mode] if mode is not None else [])
        if self.handle is None or mode is None or not self.handle.applySettings_(settings):
            self.close()
            raise DesktopStartError("WindowServer could not create the virtual display")
        self.id = int(self.handle.displayID())
        end = time.monotonic() + 5
        while self.bounds() is None:
            if time.monotonic() >= end:
                self.close()
                raise DesktopStartError("macOS did not activate the virtual display as an extended screen")
            _pump(0.05)

    def bounds(self) -> tuple[float, float, float, float] | None:
        return None if self.handle is None else display_bounds(int(self.handle.displayID()))

    def close(self) -> None:
        self.handle = None


class _Pool:
    """One process's virtual displays, kept between tasks. Connecting or removing a display is a change to the
    whole Mac's screen layout: WindowServer tells every running app each time. So a display is made only when no
    kept one is free (one per seat open at the same moment), a seat that closes gives up its claim and leaves the
    display connected for the next seat, and the displays go when `release_all` is called or the process ends.
    The helper has one of these for the whole Mac; a process that runs without the helper has its own."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.seats: list[dict] = []           # {"display", "size", "owner"}; owner is None while it is free
        self.created = self.removed = 0
        self.retain = True
        self.at_exit = False

    def claim(self, width: int, height: int) -> tuple[Any, object]:
        """A connected display of that size and the claim on it: a free one that was kept, else a new one."""
        with self.lock:
            for seat in [s for s in self.seats if s["owner"] is None and s["display"].bounds() is None]:
                self._remove(seat)            # disconnected while it waited
            free = [s for s in self.seats if s["owner"] is None]
            seat = next((s for s in free if s["size"] == (width, height)), None)
            if seat is None:
                if free:                      # a free one of another size: replaced, so the count stays at one a seat
                    self._remove(free[0])
                seat = {"display": _Display(width, height), "size": (width, height), "owner": None}
                self.seats.append(seat)
                self.created += 1
                if not self.at_exit:
                    import atexit
                    atexit.register(self.shutdown)
                    self.at_exit = True
            seat["owner"] = object()
            return seat["display"], seat["owner"]

    def release(self, display: Any, owner: object) -> bool:
        """Give up `owner`'s claim; the display stays connected for the next seat. False, and nothing changes, when
        that claim is not the one on the display any more: it was released before, and the display may be another
        seat's by now."""
        with self.lock:
            seat = next((s for s in self.seats if s["display"] is display), None)
            if seat is None or owner is None or seat["owner"] is not owner:
                return False
            seat["owner"] = None
            if not self.retain or display.bounds() is None:
                self._remove(seat)
            return True

    def release_all(self) -> tuple[int, int]:
        """Disconnect every display no seat holds. Returns (disconnected, still held by open seats)."""
        with self.lock:
            free = [s for s in self.seats if s["owner"] is None]
            for seat in free:
                self._remove(seat)
            return len(free), len(self.seats)

    def leave(self) -> None:
        """This process is done with displays: the free ones go now."""
        self.release_all()

    def shutdown(self) -> None:
        """The process is ending: disconnect the free displays now, and each held one as its seat closes."""
        self.retain = False
        self.release_all()

    def counts(self) -> dict[str, int]:
        with self.lock:
            held = sum(s["owner"] is not None for s in self.seats)
            return {"created": self.created, "removed": self.removed, "connected": len(self.seats), "in_use": held}

    def _remove(self, seat: dict) -> None:
        seat["display"].close()
        self.seats.remove(seat)
        self.removed += 1


def _log(message: str) -> None:
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} display helper {os.getpid()}: {message}", file=sys.stderr, flush=True)


def serve(path: Path, linger_s: float = 30.0) -> int:
    """Run the helper on socket `path` until it has had no display and no client for `linger_s` seconds. Returns at
    once when another helper already serves that socket."""
    import fcntl
    import selectors
    import signal
    import socket

    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = open(f"{path}.lock", "a")  # noqa: SIM115 - held until the process ends: one helper a socket
    end = time.monotonic() + 3        # a helper that is on its way out lets go within this
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except OSError:
            if time.monotonic() >= end:
                return 0
            time.sleep(0.05)
    path.unlink(missing_ok=True)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    mask = os.umask(0o177)            # this user only
    try:
        listener.bind(str(path))
    finally:
        os.umask(mask)
    listener.listen(32)
    helper = secrets.token_hex(8)     # leases name it, so one from an earlier helper is told apart
    pool = _Pool()
    leases: dict[str, tuple[socket.socket, Any, object]] = {}
    clients: dict[socket.socket, dict] = {}
    stop: list[int] = []
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.append(1))
    sel = selectors.DefaultSelector()
    sel.register(listener, selectors.EVENT_READ)
    _log(f"started ({helper}) on {path}")

    def holder(display: Any) -> int | None:
        conn = next((c for c, d, _ in leases.values() if d is display), None)
        return None if conn is None else clients[conn]["pid"]

    def handle(conn: socket.socket, m: dict) -> dict:
        op = m.get("op")
        if op == "hello":
            clients[conn]["pid"] = m.get("pid")
            return {"helper": helper, "pid": os.getpid(), "protocol": PROTOCOL}
        if op == "acquire":
            made = pool.created
            try:
                display, owner = pool.claim(int(m["width"]), int(m["height"]))
            except DesktopError as e:
                return {"error": "start", "message": str(e)}
            token = secrets.token_hex(16)
            leases[token] = (conn, display, owner)
            _log(f"display {display.id} {m['width']}x{m['height']} "
                 f"{'connected' if pool.created > made else 'reused'} for pid {clients[conn]['pid']}")
            return {"helper": helper, "lease": token, "display": display.id, "created": pool.created > made}
        if op == "release":
            if m.get("helper") != helper:
                return {"error": "helper_restarted", "message": _LOST}
            held = leases.get(m.get("lease") or "")
            if held is None or held[0] is not conn:          # released already, or not this client's
                return {"released": False}
            del leases[m["lease"]]
            return {"released": pool.release(held[1], held[2])}
        if op == "release_idle":
            removed = pool.removed
            gone, held = pool.release_all()
            if pool.removed > removed:
                _log(f"disconnected {gone} idle display(s); {held} in use")
            return {"disconnected": gone, "in_use": held}
        if op == "status":
            return {**pool.counts(), "helper": helper, "pid": os.getpid(), "displays": [
                {"id": s["display"].id, "width": s["size"][0], "height": s["size"][1], "in_use": s["owner"] is not None,
                 "pid": holder(s["display"])} for s in pool.seats]}
        return {"error": "unknown", "message": f"The display helper does not know {op!r}"}

    def gone(conn: socket.socket) -> None:
        """The client closed its desktops, exited or crashed: its leases end, its displays stay."""
        mine = [token for token, held in leases.items() if held[0] is conn]
        for token in mine:
            _, display, owner = leases.pop(token)
            pool.release(display, owner)
        if mine:
            _log(f"pid {clients[conn]['pid']} went: {len(mine)} lease(s) taken back, the display(s) kept")
        sel.unregister(conn)
        clients.pop(conn)
        conn.close()

    quiet = time.monotonic()
    while not stop:
        for key, _ in sel.select(timeout=max(0.05, min(1.0, linger_s / 4))):
            conn = key.fileobj
            if conn is listener:
                conn, _ = listener.accept()
                conn.settimeout(5)
                clients[conn] = {"buf": b"", "pid": None}
                sel.register(conn, selectors.EVENT_READ)
                continue
            try:
                data = conn.recv(65536)
                if not data:
                    raise ConnectionError
                clients[conn]["buf"] += data
                while b"\n" in clients[conn]["buf"]:
                    line, _, clients[conn]["buf"] = clients[conn]["buf"].partition(b"\n")
                    conn.sendall(json.dumps(handle(conn, json.loads(line))).encode() + b"\n")
            except (OSError, ValueError):                    # gone, or not speaking the protocol
                gone(conn)
        if clients or pool.seats:
            quiet = time.monotonic()
        elif time.monotonic() - quiet >= linger_s:
            break
    listener.close()
    path.unlink(missing_ok=True)
    pool.shutdown()
    _log("stopped")
    return 0


class _Leased:
    """A display the helper holds, as the process leasing it sees it."""
    def __init__(self, pool: _Shared, helper: str, display_id: int):
        self.pool, self.helper, self.id = pool, helper, display_id

    def bounds(self) -> tuple[float, float, float, float] | None:
        """Raises LeaseLost when the helper that gave the lease has gone: macOS can hand the same display number to
        the next helper's display, which is another desktop's."""
        self.pool.check(self)
        return display_bounds(self.id)


class _Shared:
    """This process's side of the helper, with the same calls as `_Pool`. Its claims are leases: they end when it
    releases them or when this process ends, however it ends, and the displays stay connected in the helper."""

    def __init__(self, path: Path | None = None) -> None:
        self.lock = threading.RLock()
        self.path = path
        self.sock: Any = None
        self.buf = b""
        self.helper: str | None = None
        self.child: Any = None
        self.spawned = 0.0

    def claim(self, width: int, height: int) -> tuple[_Leased, str]:
        """A display of that size and the lease on it, starting the helper if none runs."""
        with self.lock:
            for attempt in (0, 1):
                self._connect(start=True)
                try:
                    r = self._ask({"op": "acquire", "width": width, "height": height})
                    break
                except (OSError, ValueError) as e:           # the helper went mid-request: once more, with a new one
                    self._drop()
                    if attempt:
                        raise DesktopStartError(f"The display helper stopped answering ({e})") from e
            if "error" in r:
                raise DesktopStartError(r["message"])
            display = _Leased(self, r["helper"], int(r["display"]))
            end = time.monotonic() + 5
            while display_bounds(display.id) is None:        # this process has not heard of the new screen yet
                if time.monotonic() >= end:
                    self.release(display, r["lease"])
                    raise DesktopStartError("macOS did not show this process the virtual display")
                from legato.background import _pump
                _pump(0.05)
            return display, r["lease"]

    def release(self, display: _Leased, hold: str | None) -> bool:
        """End the lease; the display stays connected. False, and nothing changes, when it had ended already.
        Raises LeaseLost for a lease from a helper that has gone."""
        with self.lock:
            if hold is None:
                return False
            self.check(display)
            try:
                r = self._ask({"op": "release", "helper": display.helper, "lease": hold})
            except (OSError, ValueError) as e:
                self._drop()
                raise LeaseLost(_LOST) from e
            if "error" in r:
                raise LeaseLost(r["message"])
            return bool(r["released"])

    def check(self, display: _Leased) -> None:
        """Raise LeaseLost unless the helper that gave `display` is the one this process is still connected to."""
        if display.helper != self.helper or self._closed(self.sock):
            raise LeaseLost(_LOST)

    def release_all(self) -> tuple[int, int]:
        """Disconnect every display no desktop holds, in any process. Returns (disconnected, still in use)."""
        r = self._query({"op": "release_idle"})
        return (0, 0) if r is None else (int(r["disconnected"]), int(r["in_use"]))

    def counts(self) -> dict[str, int]:
        r = self.status() or {}
        return {k: int(r.get(k, 0)) for k in ("created", "removed", "connected", "in_use")}

    def status(self) -> dict | None:
        """The helper's displays and who holds them. None when no helper is running."""
        return self._query({"op": "status"})

    def leave(self) -> None:
        """This process is done with displays: its leases end, and the displays stay for the next process."""
        with self.lock:
            self._drop()

    def _query(self, message: dict) -> dict | None:
        with self.lock:
            try:
                return self._ask(message) if self._connect(start=False) else None
            except (OSError, ValueError):
                self._drop()
                return None

    @staticmethod
    def _closed(sock: Any) -> bool:
        """Whether the helper's end has closed. Nothing arrives unasked, so data to read here is the end of file."""
        import select
        import socket
        if sock is None:
            return True
        try:
            if not select.select([sock], [], [], 0)[0]:
                return False
            return not sock.recv(1, socket.MSG_PEEK)
        except (OSError, ValueError):
            return True

    def _drop(self) -> None:
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
        self.sock, self.buf, self.helper = None, b"", None

    def _ask(self, message: dict) -> dict:
        self.sock.sendall(json.dumps(message).encode() + b"\n")
        while b"\n" not in self.buf:
            data = self.sock.recv(65536)
            if not data:
                raise ConnectionError("the display helper closed the connection")
            self.buf += data
        line, _, self.buf = self.buf.partition(b"\n")
        return json.loads(line)

    def _connect(self, start: bool) -> bool:
        """Connect to the helper, starting one when `start` and none answers. False when none runs."""
        import socket
        if self.sock is not None and not self._closed(self.sock):
            return True
        self._drop()
        path = self.path or socket_path()
        end = time.monotonic() + 15
        while True:
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.sock.settimeout(30)
            try:
                self.sock.connect(str(path))
                hello = self._ask({"op": "hello", "pid": os.getpid(), "protocol": PROTOCOL})
            except (OSError, ValueError):
                self._drop()
            else:
                if hello.get("protocol") != PROTOCOL:
                    self._drop()
                    raise DesktopStartError(
                        f"A display helper from another Legato version is running (pid {hello.get('pid')}). Close "
                        f"the desktops that use it, stop it (kill {hello.get('pid')}) and try again.")
                self.helper = hello["helper"]
                return True
            if not start:
                return False
            now = time.monotonic()
            if (self.child is None or self.child.poll() is not None) and now - self.spawned >= 1.0:
                self._spawn(path)
                self.spawned = now
            if now >= end:
                raise DesktopStartError(f"The display helper did not start (its log: {_log_path(path)})")
            time.sleep(0.05)

    def _spawn(self, path: Path) -> None:
        import subprocess
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with _log_path(path).open("a") as log:
            # Its own session, so that it outlives this process and whatever stops this process's group. None of
            # this process's pipes: an MCP server's stdout is its client's protocol stream.
            self.child = subprocess.Popen([*_COMMAND, "serve", "--socket", str(path)], stdin=subprocess.DEVNULL,
                                          stdout=log, stderr=log, start_new_session=True)


def _log_path(path: Path) -> Path:
    return path.with_name("display-helper.log")


def main(argv: list[str] | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="python -m legato.display_helper",
                                 description="The process that holds this Mac's Legato virtual displays")
    ap.add_argument("command", nargs="?", choices=("serve", "status", "release"), default="serve",
                    help="serve: run the helper (the first desktop does this). status: list the displays and the "
                         "process holding each. release: disconnect the displays no desktop holds")
    ap.add_argument("--socket", type=Path, help="the helper's socket (default: ~/.cache/legato/displays.sock)")
    ap.add_argument("--linger", type=float, default=30.0, metavar="S",
                    help="serve: exit after S seconds with no display and no client (default 30)")
    a = ap.parse_args(argv)
    path = a.socket or socket_path()
    if a.command == "serve":
        return serve(path, a.linger)
    client = _Shared(path)
    state = client.status()
    if state is None:
        print("no display helper is running: no Legato display is connected")
        return 0
    if a.command == "release":
        gone, held = client.release_all()
        print(f"disconnected {gone} virtual display{'' if gone == 1 else 's'}"
              + (f"; {held} still in use by open desktops" if held else ""))
        return 0
    print(f"display helper pid {state['pid']}: {state['connected']} connected, {state['in_use']} in use "
          f"({state['created']} made and {state['removed']} disconnected since it started)")
    for d in state["displays"]:
        print(f"  display {d['id']}  {d['width']}x{d['height']}  "
              + (f"held by pid {d['pid']}" if d["in_use"] else "free"))
    return 0


if __name__ == "__main__":
    sys.exit(main())

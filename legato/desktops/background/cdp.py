"""Chrome's DevTools protocol, for the Chrome background mode runs itself (`MacApp` with a profile of its own).

Since Chrome 158 a web page's elements ignore presses through Accessibility, and keys posted to Chrome's process don't
reach a page while Chrome is in the back. A Chrome that Legato starts with `--remote-debugging-port=0` takes clicks,
typing, keys, scrolling and navigation over its DevTools socket instead, without coming to the front. The port is in
the profile's DevToolsActivePort file and listens on 127.0.0.1 only. The socket is a minimal WebSocket client (text
frames, no extensions), so no package is needed for it.
"""
from __future__ import annotations

import base64
import json
import os
import socket
import struct
import time
import urllib.request
from pathlib import Path
from typing import Any

from legato.desktops.env import DesktopError

# key name (LocalEnv.key's) -> (DOM key, DOM code, Windows virtual key code, text it types)
KEYS = {"enter": ("Enter", "Enter", 13, "\r"), "tab": ("Tab", "Tab", 9, ""), "space": (" ", "Space", 32, " "),
        "backspace": ("Backspace", "Backspace", 8, ""), "esc": ("Escape", "Escape", 27, ""),
        "delete": ("Delete", "Delete", 46, ""), "home": ("Home", "Home", 36, ""), "end": ("End", "End", 35, ""),
        "pageup": ("PageUp", "PageUp", 33, ""), "pagedown": ("PageDown", "PageDown", 34, ""),
        "left": ("ArrowLeft", "ArrowLeft", 37, ""), "up": ("ArrowUp", "ArrowUp", 38, ""),
        "right": ("ArrowRight", "ArrowRight", 39, ""), "down": ("ArrowDown", "ArrowDown", 40, "")}

# modifier name -> the protocol's bit
MODIFIERS = {"alt": 1, "ctrl": 2, "command": 4, "shift": 8}

# cmd+key -> the editing command it runs on a Mac (key events from DevTools don't run them by themselves)
EDIT_COMMANDS = {("a", 4): "selectAll", ("z", 4): "undo", ("z", 12): "redo"}


class _Socket:
    """One WebSocket connection to a DevTools target: send a text message, receive the next one."""

    def __init__(self, url: str, timeout_s: float = 10.0):
        rest = url.split("://", 1)[1]
        host_port, _, path = rest.partition("/")
        host, _, port = host_port.partition(":")
        self.sock = socket.create_connection((host, int(port or 80)), timeout=timeout_s)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((f"GET /{path} HTTP/1.1\r\nHost: {host_port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                           f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise DesktopError("Chrome's DevTools socket closed during the handshake")
            head += chunk
        status = head.split(b"\r\n", 1)[0]
        if b" 101 " not in status:
            raise DesktopError(f"Chrome's DevTools socket refused the connection: {status!r}")
        self.buf = head.split(b"\r\n\r\n", 1)[1]

    def send(self, text: str) -> None:
        data, mask = text.encode(), os.urandom(4)
        n = len(data)
        head = bytes([0x81]) + (bytes([0x80 | n]) if n < 126 else
                                bytes([0x80 | 126]) + struct.pack(">H", n) if n < 1 << 16 else
                                bytes([0x80 | 127]) + struct.pack(">Q", n))
        self.sock.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def _read(self, n: int) -> bytes:
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise DesktopError("Chrome's DevTools socket closed")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def recv(self) -> str:
        message = b""
        while True:
            b0, b1 = self._read(2)
            n = b1 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._read(8))[0]
            payload = self._read(n)
            op = b0 & 0x0F
            if op == 0x8:
                raise DesktopError("Chrome's DevTools socket closed")
            if op == 0x9:                         # ping: answered with a pong
                self.sock.sendall(bytes([0x8A, 0x80 | len(payload)]) + b"\0\0\0\0" + payload)
                continue
            if op in (0x0, 0x1, 0x2):
                message += payload
                if b0 & 0x80:
                    return message.decode("utf-8", "replace")

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


class DevTools:
    """The DevTools socket of the Chrome running with `profile`. Each call names the page by its URL (the one its
    window's Accessibility page shows): the tab of that window, not another tab of the same Chrome."""

    def __init__(self, profile: Path, wait_s: float = 15.0):
        self.profile = Path(profile)
        self.wait_s = wait_s
        self._sockets: dict[str, _Socket] = {}
        self._id = 0

    def port(self) -> int:
        end = time.monotonic() + self.wait_s
        while True:
            try:
                return int((self.profile / "DevToolsActivePort").read_text().split()[0])
            except (OSError, ValueError, IndexError):
                if time.monotonic() > end:
                    raise DesktopError("Chrome's DevTools port did not appear (was it started by Legato?)") from None
                time.sleep(0.1)

    def pages(self) -> list[dict]:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{self.port()}/json/list", timeout=5) as r:
                return [t for t in json.load(r) if t.get("type") == "page"]
        except OSError as e:
            raise DesktopError(f"Chrome's DevTools did not answer: {e}") from None

    def page(self, url: str = "") -> dict:
        """The tab showing `url`, else the first tab."""
        pages = self.pages()
        if not pages:
            raise DesktopError("Chrome has no tab to work in")
        want = url.rstrip("/")
        return next((p for p in pages if want and p.get("url", "").rstrip("/") == want), pages[0])

    def call(self, url: str, method: str, /, **params: Any) -> dict:
        """Send `method` to the tab showing `url`; its result, or DesktopError with the protocol's error."""
        target = self.page(url)
        tid = target["id"]
        sock = self._sockets.get(tid)
        if sock is None:
            sock = self._sockets[tid] = _Socket(target["webSocketDebuggerUrl"])
        self._id += 1
        try:
            sock.send(json.dumps({"id": self._id, "method": method, "params": params}))
            while True:
                reply = json.loads(sock.recv())
                if reply.get("id") == self._id:
                    break
        except (OSError, DesktopError):
            self._sockets.pop(tid, None)
            sock.close()
            raise
        if "error" in reply:
            raise DesktopError(f"Chrome refused {method}: {reply['error'].get('message')}")
        return reply.get("result") or {}

    # ------------------------------------------------------------ input, in the page's CSS pixels
    def click(self, url: str, x: float, y: float, *, button: str = "left", count: int = 1, modifiers: int = 0) -> None:
        self.call(url, "Input.dispatchMouseEvent", type="mouseMoved", x=x, y=y, modifiers=modifiers)
        for n in range(1, count + 1):
            for kind in ("mousePressed", "mouseReleased"):
                self.call(url, "Input.dispatchMouseEvent", type=kind, x=x, y=y, button=button, clickCount=n,
                          modifiers=modifiers)

    def wheel(self, url: str, x: float, y: float, dx: float, dy: float) -> None:
        self.call(url, "Input.dispatchMouseEvent", type="mouseWheel", x=x, y=y, deltaX=dx, deltaY=dy)

    def insert_text(self, url: str, text: str) -> None:
        self.call(url, "Input.insertText", text=text)

    def key(self, url: str, name: str, modifiers: int = 0) -> None:
        """Press key `name` (a LocalEnv key name such as "enter", or one character) with `modifiers` held."""
        if name in KEYS:
            key, code, vk, text = KEYS[name]
        elif len(name) == 1:
            key, vk, text = name, ord(name.upper()), name
            code = f"Key{name.upper()}" if name.isalpha() else f"Digit{name}" if name.isdigit() else ""
        else:
            raise DesktopError(f"key {name!r} has no DevTools equivalent")
        if modifiers & (MODIFIERS["command"] | MODIFIERS["ctrl"]):
            text = ""                             # a shortcut types nothing
        down = {"type": "keyDown" if text else "rawKeyDown", "key": key, "code": code, "windowsVirtualKeyCode": vk,
                "nativeVirtualKeyCode": vk, "modifiers": modifiers}
        if text:
            down |= {"text": text, "unmodifiedText": text}
        if command := EDIT_COMMANDS.get((name.lower(), modifiers)):
            down["commands"] = [command]
        self.call(url, "Input.dispatchKeyEvent", **down)
        self.call(url, "Input.dispatchKeyEvent", type="keyUp", key=key, code=code, windowsVirtualKeyCode=vk,
                  nativeVirtualKeyCode=vk, modifiers=modifiers)

    def navigate(self, url: str, to: str) -> None:
        self.call(url, "Page.navigate", url=to)

    def close(self) -> None:
        for sock in self._sockets.values():
            sock.close()
        self._sockets.clear()

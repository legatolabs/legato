"""Run a Legato task in a new background tab of the user's running Chrome profile.

Install Legato and Playwright (`pip install legatolabs 'playwright>=1.60'`; Chrome is already installed).
In Chrome 144+, enable remote debugging in chrome://inspect/#remote-debugging and approve the connection.
Run one process per agent, e.g. python examples/signed_in_tab.py https://example.com 'Read the page title'.
Each task closes its own tab at the end. The default endpoint file is for stable Chrome on macOS.
"""
from __future__ import annotations

import argparse
import os
import sys
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator
from urllib.parse import urlsplit

import legato
from legato import safety
from playwright.sync_api import Page, sync_playwright


def endpoint(port_file: Path) -> str:
    try:
        port, path = port_file.read_text().splitlines()[:2]
        if not (0 < int(port) < 65536 and path.startswith("/devtools/browser")):
            raise ValueError
    except (OSError, ValueError) as e:
        raise RuntimeError("Enable remote debugging in your running Chrome profile and check --port-file") from e
    return f"ws://127.0.0.1:{int(port)}{path}"


KEYS = {"ctrl": "Control", "super": "Meta", "cmd": "Meta", "shift": "Shift", "alt": "Alt",
        "Return": "Enter", "BackSpace": "Backspace", "Prior": "PageUp", "Next": "PageDown",
        "Left": "ArrowLeft", "Right": "ArrowRight", "Up": "ArrowUp", "Down": "ArrowDown", "space": "Space"}


def execute(page: Page, action: legato.Action) -> None:
    if page.evaluate("document.visibilityState") != "hidden":
        raise safety.Unavailable("The agent tab is visible. Switch back to your own tab to resume.")
    kind = action.type
    if kind == "type":
        page.keyboard.insert_text(action.text or "")
    elif kind == "key":
        for chord in (action.keys or "").split():
            page.keyboard.press("+".join(KEYS.get(k, k) for k in chord.split("+")))
    elif kind == "scroll":
        if action.x is not None and action.y is not None:
            page.mouse.move(action.x, action.y)
        dx, dy = {"up": (0, -1), "down": (0, 1), "left": (-1, 0), "right": (1, 0)}[action.direction or "down"]
        pixels = (action.amount or 3) * 60
        page.mouse.wheel(dx * pixels, dy * pixels)
    elif kind == "drag":
        page.mouse.move(action.x, action.y)
        page.mouse.down()
        try:
            page.mouse.move(action.x2, action.y2, steps=12)
        finally:
            page.mouse.up()
    elif kind in ("click", "double_click", "triple_click", "right_click"):
        modifiers = [KEYS.get(k, k) for k in (action.keys or "").split("+") if k]
        held = []
        try:
            for key in modifiers:
                page.keyboard.down(key)
                held.append(key)
            page.mouse.click(action.x, action.y, button="right" if kind == "right_click" else "left",
                             click_count={"double_click": 2, "triple_click": 3}.get(kind, 1))
        finally:
            for key in reversed(held):
                page.keyboard.up(key)
    elif kind == "wait":
        time.sleep(0.3)
    else:
        raise safety.Unavailable(f"Unsupported tab action: {kind}")


@contextmanager
def signed_in_tab(url: str, port_file: Path, *, fixed_wait_s: float | None = None) -> Iterator[legato.Env]:
    """Open an agent-owned tab and route Legato actions to that page."""
    if urlsplit(url).scheme not in ("http", "https"):
        raise ValueError("Use an HTTP or HTTPS webpage")
    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(endpoint(port_file), no_defaults=True, timeout=60000)
        context = browser.contexts[0]
        control = browser.new_browser_cdp_session()
        marker = "about:blank#legato-" + uuid.uuid4().hex
        target_id = None
        try:
            with context.expect_page(predicate=lambda p: p.url == marker, timeout=10000) as opened:
                target_id = control.send("Target.createTarget", {"url": marker, "background": True})["targetId"]
            page = opened.value
            page.goto(url, wait_until="domcontentloaded")
            env = legato.Env(lambda: page.screenshot(scale="css", timeout=10000),
                             lambda action: execute(page, action), fixed_wait_s=fixed_wait_s)
            yield env
        finally:
            if target_id and browser.is_connected():
                control.send("Target.closeTarget", {"targetId": target_id})


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("url")
    parser.add_argument("task")
    default = Path.home() / "Library/Application Support/Google/Chrome/DevToolsActivePort"
    parser.add_argument("--port-file", type=Path, default=Path(os.environ.get("LEGATO_CHROME_PORT_FILE", default)))
    args = parser.parse_args()
    with signed_in_tab(args.url, args.port_file) as env:
        result = legato.run(args.task, desktop=env)
        print(result.answer or result.error or result.status)
        return 0 if result.done else 1


if __name__ == "__main__":
    sys.exit(main())

"""Background mode (macOS): the agent works in one app's window while the person keeps using the Mac.

    env = legato.local(background="TextEdit")
    agent.run("Write a short note and save it as note", env)

The agent works in a window of its own: a new window (a browser's New Window) or a new document (TextEdit's New),
opened through the app's menu when the desktop opens, and the windows that appear from its own actions (a document
it opens, a sheet). It never steers the person's other windows or tabs. Only an app with neither (Calculator, Chess,
Notes) is worked in its front window, and `describe()` says so. It sees only its window, captured even when other
windows cover it, and its coordinates are points in that window. Nothing it does moves the person's pointer, changes
the app in front or touches the clipboard:

- **Typing and shortcuts** are key events posted to the app's process (`CGEventPostToPid`), not to the system.
- **Clicks** go through Accessibility, because a mouse click posted to a process lands nowhere (tested on TextEdit,
  Safari and Chrome, issue #33). The element at the click is pressed (buttons, links, checkboxes, menu items),
  focused (text fields), selected (rows, cells), or, in text, the insertion point is placed at that character.
  Double and triple clicks in text select the word and the line.
- **Scrolling** moves the scroll bar of the area under the point.
- **Reading** (`read()`, the MCP server's `desktop_read`): the window's text from its Accessibility tree, as a short
  outline, so a program can check what it says without a screenshot.

What has no Accessibility equivalent is not run, and the model is told why (`legato.safety.Unavailable`): drags, a
click on something that can't be pressed, focused or selected (a canvas, an empty area), and anything outside the
app (the Dock, the menu bar, Spotlight, other apps). Hiding the app, and the window's close, minimize and zoom
buttons, are refused too: the agent needs the window as it is. The person should not use the same app while the
agent does: its keys go to whatever has focus in that app.

Needs Accessibility and Screen Recording permission for the app that runs Python, and
pyobjc-framework-ApplicationServices (in the `local` extra on macOS).
"""
from __future__ import annotations

import sys
from typing import Any

from legato import safety
from legato.desktops.background.capture import Capture
from legato.desktops.background.common import _str, own_browser
from legato.desktops.background.input import Input
from legato.desktops.background.mac import BUNDLE_ID, MacApp, browser_profile, bundle_id_for_name  # noqa: F401
from legato.desktops.background.windows import Windows, other_browser
from legato.desktops.env import DesktopError, DesktopStartError, Env
from legato.desktops.local import LocalEnv
from legato.desktops.settle import LOCAL_RULES, Waiter


class BackgroundEnv(Windows, Capture, Input, LocalEnv):
    """A window of one app on this Mac, driven without taking the screen (see the module docstring).

    `app` is the app's name ("TextEdit") or bundle id ("com.apple.Safari"); it is started in the background if it is
    not running. window="own" (the default) opens a window or document of its own through the app's menu when it can
    (`describe()` says which); window="front" works in the app's front window, the person's, as before. `close()`
    closes the browser windows it opened. `mac` is the macOS layer (`MacApp`), for tests. `confirm` works as in
    `legato.local`: risky keys and typed commands wait for the person's yes. The person's own stop signals (the mouse
    in a corner, Escape held) don't apply here, since the mouse and keyboard stay theirs: stop the run from the program
    running it."""

    def __init__(self, app: str, mac_cmd: bool = True, fixed_wait_s: float | None = None, *,
                 confirm: safety.Confirm | str | None = "auto", mac: Any = None, launch_s: float = 30.0,
                 window: str = "own"):
        if mac is None and sys.platform != "darwin":
            raise DesktopStartError("background mode is macOS only: use legato.local() or a sandbox elsewhere")
        own = own_browser(app) if window == "own" else None
        if window == "own" and other_browser(app) and own is None:
            raise DesktopStartError(
                f"background mode works in Safari, Firefox and Chrome, not {app} yet: in {app} its keys and screenshots "
                f"can reach your own {app} windows instead of the one it opens. Use Safari (--app Safari, or "
                "app=\"Safari\"), Firefox or Chrome, or the whole screen (--screen)")
        self._check_mac_input = mac is None
        self.mac = True                       # LocalEnv: Ctrl shortcuts are sent as Cmd
        self.mac_cmd = mac_cmd
        self.gui = None
        self.paste = None
        self._clip = None
        self._typed = ""
        self._failsafe = ()
        self.escape = None
        self.refocus = False
        self.mackeys = self.macmouse = None
        self.wait_scope, self.wait = "app", "screen"
        self.confirm = safety.default_confirm() if confirm == "auto" else confirm
        # Firefox and Chrome give posted keys to their active window, which can be the person's: Legato runs a copy of
        # its own (Chrome's then driven over DevTools, legato.desktops.background.cdp)
        self.m = mac or MacApp(app, launch_s=launch_s, profile=browser_profile(own) if own else None)
        self.app = app
        self.win: dict | None = None          # the window the latest screenshot showed
        self._kinds: dict[int, bool] = {}     # window id: is it a real window (True) or a bubble (False)
        self._bubbles: set[int] = set()       # the bubbles in front at the latest look
        self.opened: list = []                # browser windows this desktop opened, which close() closes
        self.own: list[int] = []              # the windows this desktop works in (window ids), oldest first
        self.known: set[int] = set()          # the app's other windows: the person's, or other desktops'
        self.kind = "attached"                # "window" or "document" (its own), or "attached" (the front one)
        self.fresh: Any = None                # its own browser window, before any page was loaded in it
        self._ax: dict[int, Any] = {}         # window id -> its Accessibility element, for the windows it opened
        self._acting = False                  # windows that appear while it acts are its own
        Env.__init__(self, self._png, self._exec, fixed_wait_s=fixed_wait_s)
        self.waiter = Waiter(self._digest, rules=LOCAL_RULES)
        self.last_front: dict = {}
        if window == "own":
            before = self.m.front_pid()
            self._open_own()
            self.give_back_front(before)          # Safari came to the front as a tester's desktop opened, and stayed

    def describe(self) -> str:
        """Which window this desktop works in, for the person and the model: 'a new Safari window', 'a new TextEdit
        document ("Untitled 7")', or the front window it was attached to, named."""
        title = ""
        try:
            el = self._ax_window() if (self.win is not None or self.own) else None
            title = _str(self.m.attr(el, "AXTitle")) if el is not None else ""
        except DesktopError:
            pass
        named = f' ("{title}")' if title else ""
        if self.kind == "window":
            return f"a new {self.app} window of its own"
        if self.kind == "document":
            return f"a new {self.app} document{named}"
        return (f"{self.app}'s front window{named}, already open ({self.app} has no New Window or New Document, so "
                "the agent works in it)")

    def stop_requested(self) -> str | None:
        return None


def background(app: str, mac_cmd: bool = True, fixed_wait_s: float | None = None, *,
               confirm: safety.Confirm | str | None = "auto", launch_s: float = 30.0) -> BackgroundEnv:
    """`app`'s front window on this Mac, worked in the background (see the module docstring). launch_s: how long to
    wait for the app to start if it is not running. Raises legato.DesktopStartError when it can't be opened."""
    return BackgroundEnv(app, mac_cmd=mac_cmd, fixed_wait_s=fixed_wait_s, confirm=confirm, launch_s=launch_s)


def local(mac_cmd: bool = True, fixed_wait_s: float | None = None, *,
          confirm: safety.Confirm | str | None = "auto", wait_scope: str = "screen", background: str | None = None,
          **options: Any) -> LocalEnv:
    """This computer's screen, mouse and keyboard, for `Harness.run`. `confirm(description) -> bool` is asked before
    a risky action (the list is in `legato.safety`). The default, "auto", asks in the terminal when stdin is one and
    asks nothing in an unattended run; `confirm=None` never asks; `confirm=legato.safety.deny` refuses them all.
    wait_scope="app" (macOS): the wait for the screen watches only the front app's windows. `options` go to LocalEnv
    (wait="screen" | "cells" | "ax" | "ax|cells": what decides that the screen has settled; hide_terminal=False:
    on Windows and Linux (X11), leave the terminal this program runs in, in front, instead of minimising it).
    background="TextEdit" (macOS): work in that app's window only, without moving the mouse or taking the screen, so
    the person can keep using the Mac (`legato.background`). Raises legato.DesktopStartError when it can't be opened
    (an app that is not installed, no screen to capture), legato.DesktopError when it fails later."""
    if background is not None:
        return BackgroundEnv(background, mac_cmd=mac_cmd, fixed_wait_s=fixed_wait_s, confirm=confirm)
    return LocalEnv(mac_cmd=mac_cmd, fixed_wait_s=fixed_wait_s, confirm=confirm, wait_scope=wait_scope, **options)

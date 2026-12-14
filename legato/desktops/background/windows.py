"""Background mode's windows: opening one of its own through the app's menu, telling its windows from the
person's and other desktops', loading a page, and closing what it opened."""
from __future__ import annotations

import re
import threading
import time
from typing import Any

from legato.desktops.background.common import FIREFOX, _same, _str, _url
from legato.desktops.background.stall import _mark, _theirs, _unmark
from legato.desktops.env import DesktopError

# a cmd+N menu item that makes a fresh window ("New Window", "New Finder Window") or document ("New", "New Document");
# others ("New Note", "New Game", "New Playlist") would change the person's data, so they are not pressed
FRESH_WINDOW = re.compile(r"new(\s+\w+)?\s+window", re.I)


FRESH_DOCUMENT = re.compile(r"new((\s+\w+)?\s+document)?", re.I)


# which desktop works in which window, across the desktops of this process (two MCP desktops in one app); other
# Legato processes' windows are in _windows_dir() (_mark, _theirs)
_CLAIMS: dict[tuple[int, int], int] = {}


_MAKING: dict[int, int] = {}              # pid -> desktops opening a window there right now


_LOCK = threading.Lock()


# Background mode keeps to a window of its own in Safari. In other browsers it can't yet be sure to: in Firefox (24 Nov
# 2026) a run's screenshots and keys reached the person's own Firefox window and changed its selected tab, although
# the new window it worked in was its own. So any other browser is refused, unless window="front" asks for the front
# window on purpose. Known by name or bundle id, else by an Info.plist that opens http links.
OTHER_BROWSERS = re.compile(r"chrom|firefox|mozilla|brave|\bedge(mac)?\b|vivaldi|\bopera\b|\barc\b|thebrowser|"
                            r"librewolf|waterfox|floorp|zen[- ]browser|tor ?browser|orion|duckduckgo|mullvad|sigmaos",
                            re.I)


def other_browser(app: str) -> bool:
    """Is `app` (a name such as "Firefox", or a bundle id) a web browser other than Safari?"""
    if app.strip().lower() in ("safari", "com.apple.safari"):
        return False
    if OTHER_BROWSERS.search(app):
        return True
    try:                                          # an unknown name: does the app say it opens web links?
        from AppKit import NSWorkspace
        from Foundation import NSBundle
        ws = NSWorkspace.sharedWorkspace()
        url = ws.URLForApplicationWithBundleIdentifier_(app) if "." in app and " " not in app else None
        path = url.path() if url is not None else ws.fullPathForApplication_(app)
        info = (NSBundle.bundleWithPath_(path).infoDictionary() or {}) if path else {}
        schemes = {str(x).lower() for t in (info.get("CFBundleURLTypes") or []) for x in (t.get("CFBundleURLSchemes") or [])}
        bid = str(info.get("CFBundleIdentifier") or "")
    except Exception:  # noqa: BLE001 - no AppKit (tests, Linux) or an odd bundle: go by the name alone
        return False
    return bool(schemes & {"http", "https"}) and bid != "com.apple.Safari"


REAL_SUBROLES = {"AXStandardWindow", "AXDialog", "AXSystemDialog", "AXFloatingWindow"}


BROWSER_PAGES = ("about:", "chrome:", "chrome-search:", "favorites:", "safari-resource:", "topsites:", "edge:",
                 "brave:", "bookmarks:", "history:")      # a new window's own page, before it goes anywhere


def _is_page(now: str, asked: str) -> bool:
    """Is `now` the page `asked` for, or where it led (a redirect), rather than a new window's own page?"""
    if not now:
        return False
    if now.rstrip("/") == asked.rstrip("/"):
        return True
    return not now.startswith(BROWSER_PAGES)


class Windows:
    """BackgroundEnv's windows: which it works in, and opening, focusing and closing them."""

    # ------------------------------------------------------------ its own window
    def _open_own(self) -> None:
        """Open a window of its own: the app's cmd+N menu item when it makes a fresh window or document. An app that
        just started gets a moment for its menu bar (a restored window of the person's must not be taken instead)."""
        until = getattr(self.m, "window_until", 0.0)
        if getattr(self.m, "profile", None) is not None and getattr(self.m, "launched", False) and self._take_first():
            return
        item = self._menu_item("n", 0)
        while item is None and time.monotonic() < min(until, time.monotonic() + 10.0):
            time.sleep(0.25)
            item = self._menu_item("n", 0)
        title = _str(self.m.attr(item, "AXTitle")) if item is not None else ""
        kind = "window" if FRESH_WINDOW.fullmatch(title) else "document" if FRESH_DOCUMENT.fullmatch(title) else ""
        if not kind or self.m.attr(item, "AXEnabled") is False:
            return                                # attached: its front window, named by describe()
        made = self._make_window(item)
        if made is not None:
            self.kind = kind
            if kind == "window":
                self.opened.append(made)
                self.fresh = made

    def _take_first(self) -> bool:
        """A Firefox of its own that Legato just started: its first window is this desktop's, rather than a second
        one beside it that could leave the keys with the first. True once it is taken."""
        end = max(time.monotonic() + 5.0, getattr(self.m, "window_until", 0.0))
        while time.monotonic() < end:
            for el in self.m.attr(self.m.app, "AXWindows") or []:
                frame = self.m.frame(el)
                for w in self.m.windows():
                    if w["layer"] == 0 and frame is not None and _same(frame, w):
                        self._claim(w["id"])
                        self._ax[w["id"]] = el
                        self.opened.append(el)
                        self.fresh, self.kind = el, "window"
                        return True
            time.sleep(0.2)
        return False

    def _make_window(self, item: Any) -> Any:
        """Press `item` (New Window, New) and take the window it opens as this desktop's: its Accessibility element,
        or None. The app's windows before it are left alone from then on."""
        import os
        pid = getattr(self.m, "pid", 0)
        with _LOCK:
            _MAKING[pid] = _MAKING.get(pid, 0) + 1
        making = f"making-{pid}-{os.getpid()}"
        _mark(making)
        try:
            before = {w["id"] for w in self.m.windows()}
            had = list(self.m.attr(self.m.app, "AXWindows") or [])
            if not self.m.perform(item, "AXPress"):
                return None
            end = time.monotonic() + 5.0
            while time.monotonic() < end:
                new_ax = [w for w in self.m.attr(self.m.app, "AXWindows") or [] if w not in had]
                if new_ax:
                    frame = self.m.frame(new_ax[0])
                    for w in self.m.windows():
                        if w["id"] not in before and w["layer"] == 0 and (frame is None or _same(frame, w)) \
                                and not _theirs(pid, w["id"], making=False):
                            self.known |= before - set(self.own)
                            self._claim(w["id"])
                            self._ax[w["id"]] = new_ax[0]
                            return new_ax[0]
                time.sleep(0.05)
            return None
        finally:
            with _LOCK:
                _MAKING[pid] -= 1
                last = _MAKING[pid] == 0
            if last:
                _unmark(making)

    def _claim(self, wid: int, exclusive: bool = True) -> None:
        """Take window `wid` as its own. Exclusive (a window it opened, or one that appeared while it acted): no other
        desktop takes it. The front window an attached desktop works in is the person's, so it is not."""
        if exclusive:
            with _LOCK:
                _CLAIMS[(getattr(self.m, "pid", 0), wid)] = id(self)
            _mark(f"{getattr(self.m, 'pid', 0)}-{wid}")
        if wid not in self.own:
            self.own.append(wid)
        self.known.discard(wid)

    def _taken(self, wid: int) -> bool:
        """Has another desktop, in this process or another, taken window `wid` (or closed it)?"""
        pid = getattr(self.m, "pid", 0)
        with _LOCK:
            if _CLAIMS.get((pid, wid), id(self)) != id(self):
                return True
        return _theirs(pid, wid, making=False)

    def _others(self, wid: int) -> bool:
        """Is window `wid` another desktop's, or about to be (one is opening a window in this app)?"""
        pid = getattr(self.m, "pid", 0)
        with _LOCK:
            if _CLAIMS.get((pid, wid), id(self)) != id(self) or _MAKING.get(pid, 0) > 0:
                return True
        return _theirs(pid, wid)                  # another Legato process's

    # ------------------------------------------------------------ seeing
    def window(self) -> dict:
        """The front one of this desktop's own windows (layer 0). A window that appeared while it acted is its own (a
        document it opened, a sheet); the person's windows and other desktops' never are. Attached to an app with
        no window of its own (Calculator), it takes the app's front window on the first look, asking the app for one
        once if it has none on screen. A bubble drawn as a window of its own (TextEdit's autocorrect, Chrome's help
        bubbles) is passed over and drawn over the window under it."""
        for attempt in range(2):
            wins = [w for w in self.m.windows() if w["layer"] == 0 and w["w"] > 40 and w["h"] > 40]
            kinds = [self._is_real(w) for w in wins]
            self._bubbles = {w["id"] for w, k in zip(wins, kinds) if k is False}
            self._adopt(wins, kinds)
            mine = [w for w in wins if w["id"] in self.own]
            if mine:
                self.win = mine[0]
                self.size = (int(self.win["w"]), int(self.win["h"]))
                return self.win
            closed = DesktopError(f"the {self.app} window this desktop worked in was closed (or minimized); the "
                                  "app's other windows are the person's, so open a new desktop")
            if self.own and attempt == 1:
                raise closed
            if attempt == 0:
                unhide = getattr(self.m, "unhide", None)      # hidden with cmd+H: show it again, not in front
                if not (unhide and unhide()):
                    if self.own:
                        raise closed
                    self.m.reopen()
                # 5 s for an app that was running; an app Legato just opened gets the rest of its launch time
                until = max(time.monotonic() + 5.0, getattr(self.m, "window_until", 0.0))
                while time.monotonic() < until:
                    time.sleep(0.2)
                    if any(w["layer"] == 0 for w in self.m.windows()):
                        break
        raise DesktopError(f"{self.app} has no window on screen (is it minimized or on another Space?)")

    def _adopt(self, wins: list[dict], kinds: list) -> None:
        """Take as its own the windows that appeared while it acted, and the sheets of its windows; on the first look
        of an attached desktop, the app's front window."""
        if not self.own and self.kind == "attached":
            free = [(w, k) for w, k in zip(wins, kinds) if not self._others(w["id"])]
            front = next((w for w, k in free if k is not False), free[0][0] if free else None)
            if front is not None:
                self._claim(front["id"], exclusive=False)
                self.known |= {w["id"] for w in wins if w["id"] != front["id"]}
            return
        for w, k in zip(wins, kinds):
            wid = w["id"]
            if k is False or wid in self.own or wid in self.known:
                continue
            if self._taken(wid):
                self.known.add(wid)               # another desktop's: never this one's, even once it lets go
                continue
            if self._others(wid):
                continue                          # about to be another desktop's: decided on a later look
            if self._acting or self._sheet_of_own(w):
                if self._sheet_of_another(w, wins):
                    self.known.add(wid)           # another window's sheet (another tester's close prompt)
                    continue
                self._claim(wid)
            else:
                self.known.add(wid)               # appeared while it did nothing: the person's

    def _sheet_of_another(self, w: dict, wins: list[dict]) -> bool:
        """Is `w` a sheet hanging from a window that isn't this desktop's? A close prompt on another process's window
        appeared while this desktop acted, and was taken as its own: its form reached the model."""
        mine = [x for x in wins if x["id"] in self.own]
        for el in self.m.attr(self.m.app, "AXWindows") or []:
            if any(_same(self.m.frame(el), x) for x in mine):
                continue
            if any(self.m.attr(k, "AXRole") == "AXSheet" and _same(self.m.frame(k), w)
                   for k in self.m.attr(el, "AXChildren") or []):
                return True
        return False

    def _sheet_of_own(self, w: dict) -> bool:
        """Is `w` a sheet of the window it works in (a save sheet that came after its action had settled)?"""
        if self.win is None:
            return False
        for el in self.m.attr(self.m.app, "AXWindows") or []:
            if _same(self.m.frame(el), self.win):
                return any(self.m.attr(k, "AXRole") == "AXSheet" and _same(self.m.frame(k), w)
                           for k in self.m.attr(el, "AXChildren") or [])
        return False

    def _is_real(self, w: dict) -> bool | None:
        """True for a window or sheet of the app's own (Accessibility calls it a standard window, a dialog or a
        sheet), False for a bubble or popover drawn as a window, None when Accessibility can't tell. What its
        Accessibility window says is kept per window; "not listed" is asked again (a new window is listed late)."""
        if w["id"] in self._kinds:
            return self._kinds[w["id"]]
        listed = list(self.m.attr(self.m.app, "AXWindows") or [])
        if not listed:
            return None
        for el in listed:
            if _same(self.m.frame(el), w):
                sub = self.m.attr(el, "AXSubrole")
                if sub is None:
                    return None
                self._kinds[w["id"]] = sub in REAL_SUBROLES
                return self._kinds[w["id"]]
            if any(self.m.attr(k, "AXRole") == "AXSheet" and _same(self.m.frame(k), w)
                   for k in self.m.attr(el, "AXChildren") or []):
                self._kinds[w["id"]] = True
                return True
        return False                             # the app lists its windows, and not this one: a bubble

    def focus_window(self, title: str) -> str:
        """Its own window is the only one it works in: naming its app or that window brings the window forward in
        the app (the screen's front app is the person's); any other app is refused."""
        t = title.strip().lower()
        names = {self.app.lower(), str(getattr(self.m, "name", "") or "").lower()} - {""}
        win = str((self.win or {}).get("name") or "").lower()
        if t and (t in names or t.removesuffix(".app") in names or (win and t in win)):
            self._focus_own()
            return f"focused {self.app}"
        return (f"not available in background mode: this desktop works only in {self.app}'s window, so it cannot "
                f"bring {title} forward. Do the task in {self.app}, or use the whole screen for other apps")

    def _focus_own(self, target: Any = None) -> bool | None:
        """Make its window the app's main window, so keys posted to the app (and menu items) reach it rather than
        another window of the app (the person's, or another desktop's): checked on Safari with two windows. False
        when another window still has the keyboard after that (something else made it main), None when it can't be
        told."""
        el = target
        if el is None:
            try:
                self.window()
                el = self._ax_window()
            except DesktopError:
                return None
        if el is None:
            return None
        for _ in range(3):
            if self.m.attr(el, "AXMain") is not True:
                self.m.set(el, "AXMain", True)
            focused = self.m.attr(self.m.app, "AXFocusedWindow")
            if focused is None:
                if target is None or self.m.attr(el, "AXMain") is True:
                    return True
            elif focused == el or (target is None and self._sheet_on(focused, el)):
                return True
            time.sleep(0.05)
        return False

    def _sheet_on(self, el: Any, win: Any) -> bool:
        return self.m.attr(el, "AXRole") == "AXSheet" and self.m.attr(el, "AXParent") == win

    def give_back_front(self, before: int | None) -> None:
        """If the app took the front (some apps and browsers do on their own), give it back to the person's app."""
        if before is not None and before != self.m.pid and self.m.front_pid() == self.m.pid:
            self.m.activate(before)
            self.last["front_taken"] = f"{self.app} brought itself to the front; the front was given back"

    def open_url(self, url: str, wait_s: float = 15.0) -> None:
        """Open `url` in this desktop's own browser window (a new one if it has none, or has a page in it already),
        keeping the person's app in front, and return once the page has loaded and has the keyboard focus. The window
        comes from the browser's New Window menu item and the page from its address field, both through
        Accessibility (no Apple Events permission), so the person's tabs stay as they were and out of sight, and a
        query string is kept. `close()` closes the window. If that fails, the URL goes to its window as a tab
        (`open -g`). An owned window that never shows the page raises DesktopError."""
        before = self.m.front_pid()
        try:
            win, self.fresh = self.fresh, None
            if win is None:
                item = self._menu_item("n", 0)
                if item is not None and FRESH_WINDOW.fullmatch(_str(self.m.attr(item, "AXTitle"))) \
                        and self.m.attr(item, "AXEnabled") is not False:
                    win = self._make_window(item)
                    if win is not None:
                        self.opened.append(win)
                        self.kind = "window"
            deadline = time.monotonic() + wait_s
            previous = ""
            if win is not None:
                page = self._find_role(win, "AXWebArea", limit=500)
                if page is not None:
                    previous = _url(self.m.attr(page, "AXURL"))
            if win is not None and self._load(win, url, previous, deadline):
                return
            if self._focus_own(win) is False:
                raise DesktopError(f"Could not open the URL: another {self.app} window has the keyboard")
            if win is not None and time.monotonic() >= deadline:
                raise DesktopError(f"{self.app} did not show the requested page in the window Legato opened")
            self.m.open_url(url)
            if win is not None:
                if not self._wait_page(win, url, previous, deadline):
                    raise DesktopError(f"{self.app} did not show the requested page in the window Legato opened")
                return
            for _ in range(20):                   # a browser that takes the front does so within a second or two
                time.sleep(0.1)
                if self.m.front_pid() == self.m.pid:
                    break
        finally:
            self.give_back_front(before)

    def _load(self, win: Any, url: str, previous: str, deadline: float) -> bool:
        """Type `url` into `win`'s address field and confirm it; True once its page has loaded and has the focus (so
        clicks and keys reach the page at once, not the address field). Firefox's address field is a combo box with
        no AXConfirm: it gets a Return key, posted to a Firefox whose windows are all Legato's. Chrome's has none
        either, and takes no posted keys from the back: its own Chrome navigates the tab over DevTools."""
        if (devtools := getattr(self.m, "devtools", None)) is not None:
            devtools.navigate(previous, url)
            return self._wait_page(win, url, previous, deadline, allow_fallback=True)
        firefox = bool(FIREFOX.match(self.app.strip()))
        field = self._find_role(win, "AXComboBox" if firefox else "AXTextField", limit=500)
        if field is None:
            return False
        self.m.set(field, "AXFocused", True)
        if not self.m.set(field, "AXValue", url):
            return False
        if firefox and getattr(self.m, "profile", None) is not None:
            self.m.key(36)                        # Return
        elif not self.m.perform(field, "AXConfirm"):
            return False
        return self._wait_page(win, url, previous, deadline, allow_fallback=True)

    def _wait_page(self, win: Any, url: str, previous: str, deadline: float, *, allow_fallback: bool = False) -> bool:
        start = time.monotonic()
        fallback_at = start + min(4.0, max(0.0, deadline - start) / 2)
        while True:
            page = self._find_role(win, "AXWebArea", limit=500)
            a = self._attrs(page, ["AXURL", "AXElementBusy", "AXLoaded"]) if page is not None else {}
            now = _url(a.get("AXURL"))
            if _is_page(now, url) and (now != previous or now.rstrip("/") == url.rstrip("/")):
                if a.get("AXElementBusy") is not True and a.get("AXLoaded") is not False:
                    self.m.set(page, "AXFocused", True)
                    return True
                until = deadline
            else:
                until = min(deadline, fallback_at) if allow_fallback else deadline
            left = until - time.monotonic()
            if left <= 0:
                return False
            time.sleep(min(0.05, left))

    def close(self) -> None:
        """Close the browser windows it opened (their close button, through Accessibility) and let go of its windows.
        A document it opened stays open, with what the agent wrote in it, and so does the app."""
        while self.opened:
            self._close_window(self.opened.pop())
        with _LOCK:
            for wid in self.own:
                if _CLAIMS.pop((getattr(self.m, "pid", 0), wid), None) is not None:
                    _mark(f"{getattr(self.m, 'pid', 0)}-{wid}", "closed")

    def _close_window(self, win: Any, wait_s: float = 2.0) -> None:
        """Press the window's close button, and the Close of the prompt a page with typed text puts up ("Are you sure
        you want to close this window?"): the window is its own, and five sign-up checks each left one open."""
        button = self.m.attr(win, "AXCloseButton")
        if button is None or not self.m.perform(button, "AXPress"):
            return
        end = time.monotonic() + wait_s
        while time.monotonic() < end:
            if win not in (self.m.attr(self.m.app, "AXWindows") or []):
                return
            for sheet in self.m.attr(win, "AXChildren") or []:
                if self.m.attr(sheet, "AXRole") != "AXSheet":
                    continue
                todo, seen = list(self.m.attr(sheet, "AXChildren") or []), 0
                while todo and seen < 200:
                    el, seen = todo.pop(0), seen + 1
                    if self.m.attr(el, "AXRole") == "AXButton" and \
                            _str(self.m.attr(el, "AXTitle")).strip().lower() in ("close", "close window"):
                        self.m.perform(el, "AXPress")
                        return
                    todo += list(self.m.attr(el, "AXChildren") or [])
            time.sleep(0.1)

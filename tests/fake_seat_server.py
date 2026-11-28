"""An MCP stdio server like `legato mcp --virtual-display`, for rehearsing tests/three_clients.py with no real
display and no real Safari. Usage: fake_seat_server.py FOLDER [FAULT]

What is fake: the app (tests' Browser, with one page added) and the display helper's displays, which are only numbers
(tests/display_client.py). What is real: the MCP server, VirtualDisplayEnv, the helper process and its leases.

Each server process has its own fake Safari, as tests do, but they behave like one app where the run looks:
- window numbers come from one counter in FOLDER, so a later server's window never has an earlier one's number;
- each process writes its windows to FOLDER/wins-<pid>.json, closed ones included, as WindowServer lists them;
- the page a URL opens has one text area. Keys go to the text area of the app's focused window, when that area has
  the focus, and the page then reports its value to the URL's server as the real page's script does.

FAULT plants a failure in the second server to start, which the run must stop at: "token" (its keys do not arrive),
"window" (its new window has the first server's number) or "display" (it asks for another size, so the helper makes
a second display).
"""
import fcntl
import json
import os
import sys
import urllib.parse
import urllib.request
from pathlib import Path
from types import SimpleNamespace

tests = Path(__file__).resolve().parent
sys.path.insert(0, str(tests))
import legato.background as bg  # noqa: E402
from legato import display_helper as dh, virtual_display as vd  # noqa: E402
from legato.mcp_server import build_server  # noqa: E402
from test_background import Browser, El  # noqa: E402
from test_virtual_display import fake_app  # noqa: E402
import display_client as dc  # noqa: E402

folder = Path(sys.argv[1])
FAULT = sys.argv[2] if len(sys.argv) > 2 else ""


def second_server() -> bool:
    """Has an earlier server opened a window already?"""
    try:
        return int((folder / "next-window").read_text() or 100) > 100
    except (OSError, ValueError):
        return False


def next_window() -> int:
    with open(folder / "next-window", "a+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.seek(0)
        n = int(f.read() or 100)
        if FAULT == "window" and n == 101:   # the planted failure: the second server is given the first's window
            return 100
        f.seek(0)
        f.truncate()
        f.write(str(n + 1))
        return n


class Safari(Browser):
    def __init__(self):
        super().__init__()
        self.areas = {}                      # id(window element) -> its page's text area
        self.focus = None
        self.wrote = None

    def perform(self, el, action):
        made = len(self.made)
        done = super().perform(el, action)
        if len(self.made) > made:            # File > New Window
            self.wins[0]["id"] = next_window()
        elif action == "AXConfirm":          # the address field: the page loaded
            win = el.parent.parent
            page = next((k for k in win.children if k.role == "AXWebArea"), None)
            if page is not None and id(win) not in self.areas:
                page.title = "V:"
                area = El("AXTextArea", page, value="")
                area.extra = {"AXWindow": win, "AXDescription": "name"}
                self.areas[id(win)] = area
        return done

    def windows(self):
        rows = [{"id": w["id"], "x": w["x"], "y": w["y"], "w": w["w"], "h": w["h"]} for w in self.wins]
        if rows != self.wrote:
            tmp = folder / f"wins-{os.getpid()}.tmp"
            tmp.write_text(json.dumps(rows))
            tmp.replace(folder / f"wins-{os.getpid()}.json")
            self.wrote = rows
        return super().windows()

    def element_at(self, x, y):
        for w, el in zip(self.wins, self.app.extra["AXWindows"]):
            if id(el) in self.areas and w["x"] <= x < w["x"] + w["w"] and w["y"] <= y < w["y"] + w["h"]:
                return self.areas[id(el)]
        return super().element_at(x, y)

    def attr(self, el, name):
        if name == "AXFocused" and getattr(el, "role", "") == "AXTextArea":
            return self.focus is el
        return super().attr(el, name)

    def set(self, el, name, value):
        if name in ("AXSelectedTextRange", "AXFocused") and getattr(el, "role", "") == "AXTextArea" and value is not False:
            self.focus = el
        return super().set(el, name, value)

    def key(self, code, flags=0, char=None):
        super().key(code, flags, char)
        area = self.areas.get(id(self.app.extra.get("AXFocusedWindow")))
        if area is None or self.focus is not area or not char or flags:
            return
        if FAULT == "token" and "client=2" in str(area.parent.extra["AXURL"]):
            return                           # the planted failure: the second client's keys do not arrive
        area.value += char
        page = area.parent
        page.title = "V:" + area.value
        u = urllib.parse.urlparse(str(page.extra["AXURL"]))
        who = urllib.parse.parse_qs(u.query).get("client", ["?"])[0]
        urllib.request.urlopen(f"{u.scheme}://{u.netloc}/typed?client={who}&v={urllib.parse.quote(area.value)}",
                               timeout=5).read()


dh._Display = dc.no_real_display             # this process never makes a display, whatever mode it is in
dh.socket_path = lambda: folder / "displays.sock"
dh._COMMAND = [sys.executable, str(tests / "display_client.py"), "helper", "--linger", "2"]
dh.display_bounds = lambda display_id: (2000.0 * display_id, -200.0, 1280.0, 800.0)
bg._windows_dir = vd._windows_dir = lambda: folder / "windows"
vd.sys = SimpleNamespace(platform="darwin")
state = Safari()
vd._VirtualMacApp = lambda *args, **kw: fake_app(state)()
wider = 16 if FAULT == "display" and second_server() else 0
build_server(virtual_display=lambda app, w, h: vd.VirtualDisplayEnv(app, w + wider, h, fixed_wait_s=0)).run()

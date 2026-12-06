"""Three MCP clients, one after another, on one virtual display: the check that a display outlives the process that
used it (legato.display_helper). Each client starts its own `legato mcp --virtual-display` server, opens one Safari
desktop at the same size, types its own token into its page, reads it back, and stops. Then the idle display is
released once.

    LEGATO_TEST_BACKGROUND=1 python tests/three_clients.py     # live: connects one real display, opens Safari windows
    python tests/three_clients.py --preflight                  # live: only say whether a run could start
    python tests/three_clients.py --offline /tmp/empty-folder  # the rehearsal: nothing real (tests/fake_seat_server.py)

A pass: one display id for all three clients, three distinct Safari windows that did not exist before, each page
holding its own token and no other, and exactly one display connected and one removed in WindowServer's log. The run
stops at the first failed check, releases the display, and reports which checks completed. Exit status 0 on a pass.

Clients 1 and 3 call desktop_close before they stop. Client 2 just disconnects, with its desktop open.

A live run changes this Mac's screen layout twice (one display connected, one removed), so it is opt-in. It starts
only from an ordinary desktop Space with Safari not in front: with a full-screen app's Space active, Safari's new
window opens on another Space, where Accessibility does not list it, and the desktop does not start.

The rehearsal is the same script and the same checks. Each client's server is then tests/fake_seat_server.py (a fake
Safari with a fake page, and a helper whose displays are only numbers), the window list comes from that fake, and on
a Mac WindowServer's log must show no display connected or removed at all.

Live, the ColorSync request rate is read from the system log per phase (requests a minute):
  before     the 3 minutes before the run
  client N   client 1 has the display connected by the helper; 2 and 3 reuse it
  idle N     display connected, no client
  release    the helper disconnects it
  after      no Legato display
and WindowServer's latency (a new process asking for the display list) at each step; the run stops early, and
releases, if that passes 3 s.
"""
from __future__ import annotations

import argparse
import asyncio
import collections
import datetime
import glob
import http.server
import json
import os
import socketserver
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

if sys.version_info < (3, 11):
    from exceptiongroup import BaseExceptionGroup  # anyio's TaskGroup raises the backport's

from legato import display_helper as dh

TESTS = Path(__file__).resolve().parent
W, H = 1280, 800
PAGE = b"""<html><head><title>V:</title></head><body style='margin:0'>
<textarea aria-label=name autocomplete=off style='position:fixed;left:0;top:0;width:100%;height:100%;font-size:24px'></textarea>
<script>var f=document.querySelector('textarea'), c=new URLSearchParams(location.search).get('client');
f.addEventListener('input',function(){document.title='V:'+f.value;new Image().src='/typed?client='+c+'&v='+encodeURIComponent(f.value)})</script>
</body></html>"""
CREATED = 'process == "WindowServer" AND eventMessage CONTAINS "CGXVirtualDisplayCreate) using"'
REMOVED = 'process == "WindowServer" AND eventMessage CONTAINS "enter VirtualDisplay(CGXVirtualDisplayDestroy)"'
COLORSYNC = 'process == "colorsync.displayservices" AND eventMessage CONTAINS "received XPC_DISPLAY_INFO_REQUEST"'


def failed(result) -> bool:                  # the field's name differs between versions of the mcp package
    return bool(getattr(result, "is_error", None) if hasattr(result, "is_error") else getattr(result, "isError", False))


def structured(result):
    if hasattr(result, "structured_content"):
        return result.structured_content
    return getattr(result, "structuredContent", None)


def text_of(result) -> str:
    return " ".join(c.text for c in result.content if getattr(c, "type", "") == "text")


def leaves(e: BaseException) -> list[str]:
    """The exceptions inside an ExceptionGroup, each with the line of this script it came from."""
    if isinstance(e, BaseExceptionGroup):
        return [x for sub in e.exceptions for x in leaves(sub)]
    here = [f for f in traceback.extract_tb(e.__traceback__) if f.filename.endswith("three_clients.py")]
    where = f" (three_clients.py line {here[-1].lineno}: {here[-1].line})" if here else ""
    return [f"{type(e).__name__}: {e}"[:300] + where]


def front_pid() -> int | None:
    asn = subprocess.run(["lsappinfo", "front"], capture_output=True, text=True).stdout.strip()
    out = subprocess.run(["lsappinfo", "info", "-only", "pid", asn], capture_output=True, text=True).stdout
    try:
        return int(out.split("=")[-1])
    except ValueError:
        return None


def front_name() -> str:
    asn = subprocess.run(["lsappinfo", "front"], capture_output=True, text=True).stdout.strip()
    out = subprocess.run(["lsappinfo", "info", "-only", "name", asn], capture_output=True, text=True).stdout
    return out.strip().split("=")[-1].strip('"')


def ws_latency(cap: float = 20) -> tuple[float | None, list[str]]:
    """Seconds a new process waits for WindowServer's display list, and the display ids online. None: no answer."""
    code = ("import Quartz as Q, time\nt=time.time(); e, ids, n = Q.CGGetOnlineDisplayList(16, None, None)\n"
            "print(round(time.time()-t, 3), ' '.join(hex(d) for d in ids))")
    try:
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=cap).stdout.split()
        return float(out[0]), out[1:]
    except (subprocess.TimeoutExpired, IndexError, ValueError):
        return None, []


def hands_idle() -> int:
    """Seconds since the person's last key, click or scroll."""
    import Quartz as Q
    s = Q.kCGEventSourceStateHIDSystemState
    return int(min(Q.CGEventSourceSecondsSinceLastEventType(s, k) for k in
                   (Q.kCGEventKeyDown, Q.kCGEventLeftMouseDown, Q.kCGEventRightMouseDown, Q.kCGEventScrollWheel)))


def active_space() -> list[int] | None:
    """The kind of the active Space on each display: 0 an ordinary desktop, 4 a full-screen app's. None: can't tell."""
    try:
        import objc
        from Foundation import NSBundle
        g: dict = {}
        objc.loadBundleFunctions(NSBundle.bundleWithPath_("/System/Library/PrivateFrameworks/SkyLight.framework"), g,
                                 [("CGSMainConnectionID", b"i"), ("CGSCopyManagedDisplaySpaces", b"@i")])
        kinds = []
        for d in g["CGSCopyManagedDisplaySpaces"](g["CGSMainConnectionID"]()):
            current = (d.get("Current Space") or {}).get("ManagedSpaceID")
            kinds += [int(s.get("type", -1)) for s in d["Spaces"] if s.get("ManagedSpaceID") == current]
        return kinds or None
    except Exception:  # noqa: BLE001 - a private call that a macOS version may lack
        return None


def system_log(predicate: str, since: float) -> list[float] | None:
    """When each line of the system log matching `predicate` was written, from `since` on. None off macOS."""
    if sys.platform != "darwin":
        return None
    start = datetime.datetime.fromtimestamp(since).strftime("%Y-%m-%d %H:%M:%S")
    out = subprocess.run(["log", "show", "--start", start, "--predicate", predicate, "--style", "compact"],
                         capture_output=True, text=True).stdout.splitlines()[1:]
    stamps = []
    for line in out:
        try:
            stamps.append(datetime.datetime.strptime(line[:23], "%Y-%m-%d %H:%M:%S.%f").timestamp())
        except ValueError:
            pass
    return [t for t in stamps if t >= since]


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def helper() -> dict | None:
    return dh._Shared().status()             # a new connection each time; None when no helper runs


def preflight() -> str | None:
    """Live only: why a run must not start now, or None. Prints the health readings. Connects no display."""
    if sys.platform != "darwin":
        return "a live run needs macOS (--offline FOLDER is the rehearsal)"
    latency, online = ws_latency()
    rate = len(system_log(COLORSYNC, time.time() - 180) or []) / 3
    name = front_name()
    kinds = active_space()
    st = helper()
    print(f"WindowServer answered a new process in {latency} s; displays online {online}\n"
          f"ColorSync requests over the last 3 minutes: {rate:.1f} a minute\n"
          f"front app: {name}; active Space kind: {kinds} (0 is an ordinary desktop, 4 a full-screen app's)\n"
          f"display helper: {'none running' if st is None else st}", flush=True)
    if latency is None or latency > 1.0:
        return f"WindowServer took {latency} s to answer a new process (healthy is about 0.01 s)"
    if st is not None:
        return "a display helper is already running, so this would not start from no display (release and wait)"
    if name == "Safari":
        return "Safari is in front: switch to another app (a desktop's input pauses while its app is in front)"
    if kinds is not None and any(k != 0 for k in kinds):
        return ("a full-screen app's Space is active: switch to an ordinary desktop Space (Safari's new window "
                "would open on another Space, where the desktop cannot find it)")
    return None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Three MCP clients, one after another, on one virtual display")
    ap.add_argument("--offline", metavar="FOLDER",
                    help="the rehearsal, with its files in FOLDER (a short path: it holds a Unix socket)")
    ap.add_argument("--fault", choices=("token", "window", "display"),
                    help="with --offline: plant a failure at client 2, which the run must stop at (its keys do not "
                         "arrive, it is given client 1's window, or a second display is made for it)")
    ap.add_argument("--idle", type=float, metavar="S", help="seconds between clients (default 60; offline 0)")
    ap.add_argument("--after", type=float, metavar="S", help="seconds between readings after release (default 60)")
    ap.add_argument("--after-steps", type=int, default=None, metavar="N",
                    help="readings after release (default 4; offline 0)")
    ap.add_argument("--out", metavar="FILE", help="write the result as JSON")
    ap.add_argument("--preflight", action="store_true", help="live: only say whether a run could start now")
    a = ap.parse_args(argv)
    offline = a.offline
    idle = a.idle if a.idle is not None else (0.0 if offline else 60.0)
    after = a.after if a.after is not None else (0.0 if offline else 60.0)
    after_steps = a.after_steps if a.after_steps is not None else (0 if offline else 4)
    if offline:
        Path(offline).mkdir(parents=True, exist_ok=True)
        server = [sys.executable, str(TESTS / "fake_seat_server.py"), offline, a.fault or ""]
        release = [sys.executable, str(TESTS / "display_client.py"), "helper", "release", "--socket",
                   offline + "/displays.sock"]
        dh.socket_path = lambda: Path(offline) / "displays.sock"
        # the person's window, there before any client (each fake Safari has it, as tests' Browser does)
        (Path(offline) / "wins-0.json").write_text(json.dumps([{"id": 7, "x": 100.0, "y": 50.0, "w": 400.0, "h": 300.0}]))
    else:
        if a.fault:
            ap.error("--fault needs --offline")
        why = preflight()
        if why is None and not a.preflight and os.environ.get("LEGATO_TEST_BACKGROUND") != "1":
            why = ("set LEGATO_TEST_BACKGROUND=1 to run it: this connects a real display, which changes this Mac's "
                   "screen layout, and opens Safari windows")
        print("could start" if why is None else f"not starting: {why}", flush=True)
        if why is not None or a.preflight:
            return 0 if why is None else 2
        if subprocess.run(["pgrep", "-x", "Safari"], capture_output=True).returncode:
            subprocess.run(["open", "-g", "-a", "Safari"])       # in the back; a moment for its windows and menus
            time.sleep(10)
        server = [sys.executable, "-m", "legato", "mcp", "--virtual-display"]
        release = [sys.executable, "-m", "legato.display_helper", "release"]
    live = not offline
    expect_real = 1 if live else 0           # displays WindowServer itself must log as connected, and as removed
    got = collections.defaultdict(list)      # client number -> every value its page reported

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            u = urllib.parse.urlparse(self.path)
            if u.path == "/typed":
                q = urllib.parse.parse_qs(u.query)
                got[q["client"][0]].append(q.get("v", [""])[0])
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(PAGE)

        def log_message(self, *args):
            pass

    def bounds_of(display_id):
        """The display's bounds as a new process sees them: this one runs no run loop, so it may not hear of a
        display connected after it started. Offline: where the fake server puts the helper's display of that number."""
        if offline:
            st = helper()
            there = st and any(d["id"] == display_id for d in st["displays"])
            return (2000.0 * display_id, -200.0, 1280.0, 800.0) if there else None
        code = ("import sys\nfrom legato import display_helper as dh\nb = dh.display_bounds(int(sys.argv[1]))\n"
                "print('' if b is None else ' '.join(map(str, b)))")
        try:
            out = subprocess.run([sys.executable, "-c", code, str(display_id)], capture_output=True, text=True,
                                 timeout=20).stdout.split()
        except subprocess.TimeoutExpired:
            return None
        return tuple(float(x) for x in out) if len(out) == 4 else None

    def app_windows():
        """(window number, x, y, width, height) of every ordinary Safari window WindowServer lists, closed ones it
        still lists included. Offline: the fake Safari's windows, which the fake server writes down."""
        if offline:
            out = {}
            for f in glob.glob(offline + "/wins-*.json"):
                try:
                    rows = json.loads(Path(f).read_text())
                except (OSError, ValueError):
                    continue
                out.update({r["id"]: (r["id"], r["x"], r["y"], r["w"], r["h"]) for r in rows})
            return list(out.values())
        import Quartz as Q
        out = []
        for w in Q.CGWindowListCopyWindowInfo(Q.kCGWindowListOptionAll, Q.kCGNullWindowID) or []:
            b = w.get("kCGWindowBounds") or {}
            if w.get("kCGWindowOwnerName") == "Safari" and w.get("kCGWindowLayer") == 0:
                out.append((int(w["kCGWindowNumber"]), b.get("X", 0), b.get("Y", 0), b.get("Width", 0), b.get("Height", 0)))
        return out

    def safari_windows(display_id=None):
        """Window numbers of Safari's ordinary windows; with a display id, only those wholly on that display."""
        box = None if display_id is None else bounds_of(display_id)
        if display_id is not None and box is None:
            return None
        out = []
        for wid, x, y, w, h in app_windows():
            if w < 300 or h < 100:
                continue
            if box is None or (box[0] <= x and box[1] <= y and x + w <= box[0] + box[2] and y + h <= box[1] + box[3]):
                out.append(wid)
        return sorted(out)

    srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    person, samples, stop = (front_pid() if live else None), [], threading.Event()
    phases, clients, health = [], [], []
    t0 = time.time()

    def mark(name):
        phases.append((time.time(), name))
        print(f"[{time.strftime('%H:%M:%S')}] phase: {name}", flush=True)

    def check(label):
        latency, online = ws_latency() if live else (0.0, [])
        st = helper()
        row = {"at": time.strftime("%H:%M:%S"), "step": label, "windowserver s": latency, "displays online": online,
               "helper": None if st is None else {k: st[k] for k in ("pid", "created", "removed", "connected", "in_use")}}
        health.append(row)
        print(json.dumps(row), flush=True)
        return latency is not None and latency <= 3.0

    def sampler():
        while not stop.is_set():
            samples.append((phases[-1][1] if phases else "start", front_pid()))
            stop.wait(0.05)

    async def client(n, seen_windows):
        row = {"client": n, "stop": "desktop_close, then disconnect" if n != 2 else "disconnect with the desktop open"}
        token = f"client{n}x{int(time.time()) % 10000}"
        params = StdioServerParameters(command=server[0], args=server[1:], env=dict(os.environ))
        t = time.monotonic()
        server_pid = display_id = None
        try:
            async with stdio_client(params) as (r, w):
                async with ClientSession(r, w) as s:
                    await s.initialize()
                    opened = await s.call_tool("desktop_open", {"app": "Safari", "width": W, "height": H,
                                                               "url": f"http://127.0.0.1:{port}/?client={n}"})
                    row["open s"] = round(time.monotonic() - t, 1)
                    said = text_of(opened)
                    row.update({"open said": said[:120], "open is an error": failed(opened),
                                "open structured": structured(opened)})
                    if failed(opened):
                        raise RuntimeError(said[:300])
                    did = said.split()[1]
                    st = helper()
                    held = [d for d in st["displays"] if d["in_use"]]
                    display_id, server_pid = held[0]["id"], held[0]["pid"]
                    on_display = safari_windows(display_id)
                    new = sorted(set(safari_windows() or []) - seen_windows)      # Safari windows nobody had before
                    fresh = new if on_display is None else sorted(set(new) & set(on_display))
                    row.update({"display id": hex(display_id), "display size": [held[0]["width"], held[0]["height"]],
                                "server pid": server_pid, "helper pid": st["pid"],
                                "helper counts at open": [st["created"], st["removed"], st["connected"], st["in_use"]],
                                "windows on the display": on_display, "windows not seen before": new,
                                "new windows": fresh, "its window is new": bool(fresh),
                                "its new window is on the display": None if on_display is None else bool(fresh)})
                    seen_windows.update(new)
                    if st["created"] != 1 or st["connected"] != 1:
                        row["second display"] = f"helper has made {st['created']} and has {st['connected']} connected"
                        raise RuntimeError("a second display was made: " + row["second display"])
                    size = (structured(opened) or {})
                    cx, cy = int(size.get("width", W - 32)) // 2, int(size.get("height", H - 64)) * 2 // 3
                    clicked = await s.call_tool("desktop_act", {"desktop_id": did, "action": "click", "x": cx, "y": cy})
                    typed = await s.call_tool("desktop_act", {"desktop_id": did, "action": "type", "text": token})
                    row["act errors"] = [text_of(x)[:200] for x in (clicked, typed) if failed(x)]
                    await asyncio.sleep(0.6)
                    read = await s.call_tool("desktop_read", {"desktop_id": did})
                    row["read back"] = [line.strip() for line in text_of(read).splitlines() if "client" in line][:4]
                    row["its page shows its token"] = token in text_of(read)
                    if n != 2:
                        row["close said"] = text_of(await s.call_tool("desktop_close", {"desktop_id": did}))[:80]
        except Exception as e:  # noqa: BLE001 - recorded; the run goes on to release
            row["error"] = "; ".join(leaves(e))[:900]
        row["token"] = token
        row["its page received"] = got.get(str(n), [])[-1:] or None
        row["only its page received its token"] = (
            bool(got.get(str(n))) and got[str(n)][-1] == token
            and not any(token in v for k, vs in got.items() if k != str(n) for v in vs))
        row["token ok"] = bool(row.get("its page shows its token") and row["only its page received its token"])
        end = time.monotonic() + 10
        while server_pid and alive(server_pid) and time.monotonic() < end:
            time.sleep(0.1)
        st = helper()
        row.update({"s": round(time.monotonic() - t, 1), "server process ended": bool(server_pid) and not alive(server_pid),
                    "helper counts after it stopped": None if st is None else [st["created"], st["removed"],
                                                                               st["connected"], st["in_use"]],
                    "display still connected after it stopped": display_id is not None and bounds_of(display_id) is not None,
                    "person's hands idle s": hands_idle() if live else None})
        clients.append(row)
        print(json.dumps(row), flush=True)
        print(f"RESULT client {n}: display {row.get('display id')}, new Safari window {row.get('new windows')}, "
              f"token {token}: read back {row.get('its page shows its token')}, its page received "
              f"{row['its page received']}, no other page got it {row['only its page received its token']}"
              + (f", ERROR {row['error']}" if row.get("error") else ""), flush=True)
        return row

    def first_failure(n, row):
        """The first check client `n` failed, or None. In the order the checks run."""
        if row.get("error"):
            return f"client {n} failed: {row['error']}"
        if "display id" not in row:
            return f"client {n} did not get a display"
        st = helper()
        if row.get("second display") or st is None or st["created"] != 1 or st["connected"] != 1:
            return (f"after client {n} the helper is not holding exactly one display it made once: "
                    f"{row.get('second display') or st}")
        if row["display id"] != clients[0]["display id"]:
            return f"client {n} got display {row['display id']}, not {clients[0]['display id']}"
        if not row.get("its window is new"):
            return (f"client {n} did not get a new Safari window on the display: not seen before "
                    f"{row.get('windows not seen before')}")
        if not row.get("token ok"):
            return (f"client {n}'s token did not come back: read back {row.get('its page shows its token')}, its "
                    f"page received {row['its page received']}, act errors {row.get('act errors')}")
        return None

    if live:
        threading.Thread(target=sampler, daemon=True).start()
    stopped, released, again = None, None, None
    seen = set(safari_windows() or [])
    windows_before = sorted(seen)
    print("LIVE" if live else "offline rehearsal", "| Safari windows before:", windows_before, flush=True)
    try:
        if not check("before"):
            raise SystemExit("WindowServer is slow before the run: not starting")
        if helper() is not None:
            raise SystemExit("a display helper is already running: not starting")
        for n in (1, 2, 3):
            mark(f"client {n}")
            row = asyncio.run(client(n, seen))
            if not check(f"after client {n}"):
                stopped = f"WindowServer slow after client {n}"
                break
            stopped = first_failure(n, row)
            if stopped:
                break
            mark(f"idle {n}")
            time.sleep(idle)
            check(f"after idle {n}")
    finally:
        if stopped:
            print("STOPPED:", stopped, flush=True)
        mark("release")
        released = subprocess.run(release, capture_output=True, text=True).stdout.strip()
        again = subprocess.run(release, capture_output=True, text=True).stdout.strip()
        for _ in range(5):                   # a server that is still stopping holds its lease a moment longer
            if "still in use" not in again:
                break
            time.sleep(2)
            again = subprocess.run(release, capture_output=True, text=True).stdout.strip()
        print("release ->", released, "| again ->", again, flush=True)
        time.sleep(8 if live else 0)
        check("after release")
        stop.set()
    mark("after")
    for i in range(after_steps):
        time.sleep(after)
        check(f"after +{i + 1}")
    mark("end")

    made, gone = system_log(CREATED, t0), system_log(REMOVED, t0)
    table = []
    if live:
        requests = system_log(COLORSYNC, t0 - 180) or []
        spans = [(t0 - 180, "before")] + phases
        for (start, name), (end, _) in zip(spans, spans[1:]):
            n = sum(start <= t < end for t in requests)
            table.append({"phase": name, "from": time.strftime("%H:%M:%S", time.localtime(start)), "s": round(end - start),
                          "colorsync requests": n, "per minute": round(n * 60 / max(end - start, 1), 1),
                          "displays connected": sum(start <= t < end for t in made),
                          "removed": sum(start <= t < end for t in gone)})
    ids = [c.get("display id") for c in clients]
    fresh_ids = [w for c in clients for w in c.get("new windows", [])]
    own_count = next(([h["helper"][k] for k in ("created", "removed", "connected")] for h in health
                      if h["step"] == "after release" and h["helper"]), None)
    checks = {"three clients ran": len(clients) == 3 and not any(c.get("error") for c in clients),
              "one display id for all three": len(clients) == 3 and len(set(ids)) == 1 and None not in ids,
              "three distinct windows that did not exist before": (
                  len(clients) == 3 and all(c.get("its window is new") for c in clients)
                  and len(set(fresh_ids)) >= 3 and not set(fresh_ids) & set(windows_before)),
              "three correct tokens": len(clients) == 3 and all(c.get("token ok") for c in clients),
              "the helper counted 1 made, 1 removed, 0 connected after release": own_count == [1, 1, 0]}
    if made is not None:                     # on a Mac: what WindowServer itself logged
        checks[f"WindowServer logged {expect_real} connected and {expect_real} removed"] = (
            len(made) == expect_real and len(gone) == expect_real)
    summary = {"mode": "live" if live else "offline rehearsal", "clients run": len(clients), "stopped": stopped,
               "per client": [{"client": c["client"], "display id": c.get("display id"),
                               "new Safari window": c.get("new windows"), "token": c["token"],
                               "token read back": c.get("its page shows its token"),
                               "its page received": c["its page received"], "token ok": c["token ok"],
                               "server pid": c.get("server pid"), "helper pid": c.get("helper pid"),
                               "error": c.get("error")} for c in clients],
               "Safari windows before the run": windows_before,
               "release said": released, "release again said": again,
               "helper's own count after release (made, removed, connected)": own_count,
               "WindowServer log: displays connected": None if made is None else len(made),
               "WindowServer log: displays removed": None if gone is None else len(gone),
               "checks": checks}
    if live:
        import Quartz as Q
        safari = {int(w["kCGWindowOwnerPID"]) for w in
                  Q.CGWindowListCopyWindowInfo(Q.kCGWindowListOptionAll, Q.kCGNullWindowID) or []
                  if w.get("kCGWindowOwnerName") == "Safari"}
        steal = collections.Counter(phase for phase, pid in samples if pid in safari)
        summary.update({"WindowServer latency s, max": max((h["windowserver s"] or 99) for h in health),
                        "front app was Safari, samples by phase": dict(steal), "samples": len(samples),
                        "samples with the person in a third app": sum(
                            1 for _, pid in samples if pid is not None and pid != person and pid not in safari)})
    summary["accepted"] = bool(not stopped and all(checks.values()))
    if table:
        print("\nPHASES")
        for line in table:
            print(json.dumps(line))
    print("\nSUMMARY")
    print(json.dumps(summary, indent=1))
    if a.out:
        Path(a.out).write_text(json.dumps({"summary": summary, "phases": table, "clients": clients, "health": health},
                                          indent=1))
    print("ACCEPTED" if summary["accepted"] else "NOT ACCEPTED", flush=True)
    return 0 if summary["accepted"] else 1


if __name__ == "__main__":
    sys.exit(main())

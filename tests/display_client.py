"""A Legato process for tests/test_display_helper.py. `helper ...` is the display helper with displays that are only
numbers. `client FOLDER` is a process that uses it, with a fake app, doing what each JSON line on stdin says."""
import asyncio
import itertools
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

from legato import display_helper as dh


def no_real_display(width, height):
    raise AssertionError("a test must not connect a real display")


def helper(argv):
    ids = itertools.count(1)                 # a new helper counts from 1 again, as macOS reuses display numbers

    class Display:
        def __init__(self, width, height):
            self.id, self.rect = next(ids), (0.0, 0.0, float(width), float(height))

        def bounds(self):
            return self.rect

        def close(self):
            self.rect = None

    dh._Display = Display
    return dh.main(argv)


def client(folder):
    import legato.background as bg
    from legato import Action
    from legato import virtual_display as vd
    from legato.mcp_server import build_server
    from test_background import Browser
    from test_virtual_display import fake_app

    folder = Path(folder)
    dh._Display = no_real_display            # a client never makes one, whatever mode it is started in
    dh.socket_path = lambda: folder / "displays.sock"
    dh._COMMAND = [sys.executable, __file__, "helper", "--linger", "1"]
    dh.display_bounds = lambda display_id: (2000.0 * display_id, -200.0, 1280.0, 800.0)
    # Each client's fake app is an app of its own with the same window numbers, so each keeps its own record of
    # the windows agents have. (Real clients share one app, whose window numbers differ: the live test's job.)
    bg._windows_dir = vd._windows_dir = lambda: folder / f"app-{os.getpid()}" / "windows"
    vd.sys = SimpleNamespace(platform="darwin")
    state = Browser()
    typed = []
    state.key = lambda code, flags=0, char=None: typed.append(state.app.extra["AXFocusedWindow"])
    vd._VirtualMacApp = lambda *args, **kw: fake_app(state)()
    server = build_server(virtual_display=lambda app, w, h: vd.VirtualDisplayEnv(app, w, h, fixed_wait_s=0))
    held, envs = [], []

    def do(m):
        what = m["do"]
        if what == "claim":
            display, hold = vd._POOL.claim(m.get("width", 1280), m.get("height", 800))
            held.append((display, hold))
            return {"display": display.id, "helper": display.helper, "lease": hold}
        if what == "release":
            return {"released": vd._POOL.release(*held[m["i"]])}
        if what == "open":
            before = len(state.made)
            env = vd.VirtualDisplayEnv("Safari", fixed_wait_s=0)
            envs.append(env)
            w, (x, y, width, height) = env.window(), env.display.bounds()
            return {"display": env.display.id, "window": env.wid,
                    "new": len(state.made) == before + 1 and env.m.target is state.made[-1],
                    "on_display": x <= w["x"] and y <= w["y"] and w["x"] + w["w"] <= x + width}
        if what == "use":                    # an action in the desktop's window: it needs the display to be its own
            env = envs[m["i"]]
            del typed[:]
            env.act(Action("type", text="hi"))
            return {"typed": len(typed), "own_window": all(win is env.m.target for win in typed)}
        if what == "seat":                   # several windows on one leased display, and keys to the active one
            seat = vd.Seat(fixed_wait_s=0, confirm=None)
            numbers = [seat.open("Safari") for _ in range(2)]
            del typed[:]
            seat.act(Action("type", text="hi"))
            return {"display": seat.display.id, "windows": numbers, "at": [v["x"] for v in seat.layout()],
                    "typed": len(typed), "in_active": all(w is seat.windows[seat.active].m.target for w in typed)}
        if what == "close":
            envs[m["i"]].close()
            return {}
        if what == "release_idle":
            return {"released": list(vd.release_displays())}
        if what == "status":
            return vd._POOL.status() or {}
        if what == "mcp":                    # a tool of this process's MCP server
            return {"said": asyncio.run(server.call_tool(m["tool"], m.get("args", {}))).content[0].text}
        raise ValueError(what)

    for line in sys.stdin:
        try:
            out = do(json.loads(line))
        except Exception as e:  # noqa: BLE001 - the test reads what went wrong
            out = {"error": type(e).__name__, "message": str(e)}
        print(json.dumps(out), flush=True)


if __name__ == "__main__":
    sys.exit(helper(sys.argv[2:]) if sys.argv[1] == "helper" else client(sys.argv[2]))

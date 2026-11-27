"""Opt-in test against Mousepad in one isolated X display, one D-Bus login and one app process."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

import pytest

from legato.native_window import AtspiControls, NativeWindow


@pytest.mark.skipif(sys.platform != "linux" or os.getenv("LEGATO_TEST_NATIVE_GTK") != "1",
                    reason="requires Xvfb, AT-SPI, Mousepad and xfwm4")
def test_two_native_saves_while_a_third_window_receives_keys(tmp_path):
    runtime = tmp_path / "runtime"
    runtime.mkdir(mode=0o700)
    env = dict(os.environ, HOME=str(tmp_path), XDG_RUNTIME_DIR=str(runtime),
               GSETTINGS_BACKEND="keyfile", NO_AT_BRIDGE="0")
    for key in ("DBUS_SESSION_BUS_ADDRESS", "WAYLAND_DISPLAY", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME"):
        env.pop(key, None)
    subprocess.run(["xvfb-run", "-a", "dbus-run-session", "--", sys.executable, __file__, str(tmp_path)],
                   check=True, timeout=45, env=env)


def exercise(folder: Path) -> None:
    from Xlib import X, XK, display, protocol
    from Xlib.ext import xtest

    def wait_for(check):
        end = time.monotonic() + 6
        while time.monotonic() < end:
            if check():
                return
            time.sleep(0.04)
        raise AssertionError("The native desktop did not reach its expected state")

    docs = [folder / f"{x}.txt" for x in ("alpha", "beta", "personal")]
    for path in docs:
        path.touch()
    for name, setting in (("path-in-title", "false"), ("toolbar-visible", "true")):
        subprocess.run(["gsettings", "set", "org.xfce.mousepad.preferences.window", name, setting], check=True)
    wm = subprocess.Popen(["xfwm4", "--compositor=off"])
    app = subprocess.Popen(["mousepad", "--opening-mode=window", str(docs[0])])
    try:
        def registered():
            try:
                probe = AtspiControls(app.pid)
            except RuntimeError:
                return False
            try:
                return bool(probe.windows())
            finally:
                probe.close()

        wait_for(registered)
        ctl = AtspiControls(app.pid)
        for index, path in enumerate(docs[1:]):
            subprocess.run(["mousepad", "--opening-mode=window", str(path)], check=True, timeout=5)
            wait_for(lambda: len(ctl.windows()) == index + 2)
        titles = [f"{doc.name} - Mousepad" for doc in docs]
        personal = NativeWindow(ctl, titles[2])
        screen = display.Display()
        root = screen.screen().root
        active = screen.intern_atom("_NET_ACTIVE_WINDOW")
        listed = screen.intern_atom("_NET_CLIENT_LIST")
        def activate_personal():
            clients = root.get_full_property(listed, X.AnyPropertyType)
            if clients is None or len(clients.value) < 3:
                return False
            for xid in clients.value:
                win = screen.create_resource_object("window", xid)
                name = win.get_full_property(screen.intern_atom("_NET_WM_NAME"), X.AnyPropertyType)
                if name is None or name.value not in (titles[2], titles[2].encode()):
                    continue
                current = root.get_full_property(active, X.AnyPropertyType)
                if current is not None and current.value[0] == xid and ctl.in_use(personal.window):
                    return True
                event = protocol.event.ClientMessage(window=win, client_type=active, data=(32, [2, 0, 0, 0, 0]))
                root.send_event(event, event_mask=X.SubstructureRedirectMask | X.SubstructureNotifyMask)
                screen.sync()
            return False

        wait_for(activate_personal)
        before = root.query_pointer()
        focus = screen.get_input_focus().focus
        barrier = threading.Barrier(3, timeout=8)

        def edit(i):
            own = AtspiControls(app.pid)
            try:
                win = NativeWindow(own, titles[i])
                field, = win.list_text_fields()
                barrier.wait()
                for n in range(3):
                    old = "" if n == 0 else f"{i} draft {n-1}"
                    win.replace_field_text(field["field_id"], old, f"{i} draft {n}")
                save, = [btn for btn in win.list_buttons() if btn["name"] == "Save"]
                win.press_button(save["button_id"], "Save")
                wait_for(lambda: docs[i].read_text() == f"{i} draft 2")
            finally:
                own.close()

        with ThreadPoolExecutor(2) as workers:
            jobs = [workers.submit(edit, i) for i in range(2)]
            barrier.wait()
            msg = "personal draft"
            for char in msg:
                assert screen.get_input_focus().focus == focus
                key = screen.keysym_to_keycode(XK.string_to_keysym("space" if char == " " else char))
                xtest.fake_input(screen, X.KeyPress, key)
                xtest.fake_input(screen, X.KeyRelease, key)
                screen.sync()
                time.sleep(0.025)
            for job in jobs:
                job.result()
        assert screen.get_input_focus().focus == focus
        after = root.query_pointer()
        assert (after.root_x, after.root_y) == (before.root_x, before.root_y)
        wait_for(lambda: personal.list_text_fields()[0]["value"] == msg)
        assert docs[2].read_text() == ""
        ctl.close()
        screen.close()
    finally:
        for p in (app, wm):
            p.terminate()
            p.wait(timeout=5)


if __name__ == "__main__":
    exercise(Path(sys.argv[1]))

"""An opt-in same-process TextEdit test. Opens three uniquely named temporary plain-text documents."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import os
import subprocess
import sys
import threading
import time
import uuid

import pytest
from legato.native_window import MacControls, NativeWindow


@pytest.mark.skipif(sys.platform != "darwin" or os.getenv("LEGATO_TEST_NATIVE_WINDOW") != "1",
                    reason="requires an interactive Mac with Accessibility permission")
def test_two_textedit_documents_while_a_third_owns_focus(tmp_path):
    from AppKit import NSRunningApplication, NSPasteboard
    import Quartz

    prefix = "legato-" + uuid.uuid4().hex[:10]
    docs = [tmp_path / f"{prefix}-{suffix}.txt" for suffix in ("first", "second", "personal")]
    for doc in docs:
        doc.write_text(doc.stem, encoding="utf-8")

    def open_doc(doc: Path):
        subprocess.run(["open", "-b", "com.apple.TextEdit", str(doc)], check=True, timeout=10)

    try:
        ctl = None
        wins = []
        for doc in docs:
            open_doc(doc)
            urls = {doc.as_uri(), doc.resolve().as_uri()}
            deadline = time.monotonic() + 12
            while time.monotonic() < deadline:
                if ctl is None:
                    processes = NSRunningApplication.runningApplicationsWithBundleIdentifier_("com.apple.TextEdit")
                    if processes:
                        pid = processes[0].processIdentifier()
                        ctl = MacControls(pid)
                if ctl is not None:
                    win = next((w for w in ctl.windows() if str(ctl.attr(w, "AXDocument")) in urls), None)
                    if win is not None:
                        wins.append(win)
                        break
                time.sleep(0.1)
            else:
                pytest.fail(f"TextEdit did not expose {doc.name} as a window. Check its tab settings.")

        def snapshot():
            pointer = Quartz.CGEventGetLocation(Quartz.CGEventCreate(None))
            front = ctl.attr(ctl.system, "AXFocusedApplication")
            if front is None and ctl.attr(ctl.app, "AXFrontmost"):
                front = ctl.app
            return (front, ctl.attr(ctl.app, "AXFocusedWindow"),
                    ctl.attr(ctl.app, "AXFocusedUIElement"), pointer.x, pointer.y,
                    NSPasteboard.generalPasteboard().changeCount())

        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            before = snapshot()
            visible_docs = {str(ctl.attr(w, "AXDocument")) for w in ctl.windows()}
            if (before[0] == ctl.app and before[1] == wins[2] and before[2] is not None
                    and all(d.as_uri() in visible_docs or d.resolve().as_uri() in visible_docs for d in docs)):
                break
            time.sleep(0.1)
        else:
            pytest.fail("TextEdit must be frontmost with three distinct windows and a focused control "
                        "in the personal document before workers start.")
        barrier = threading.Barrier(2, timeout=10)
        def edit(i):
            c = MacControls(pid)
            window = NativeWindow(c, c.title(wins[i]))
            fields = window.list_text_fields()
            field, = [f for f in fields if f["value"] == docs[i].stem]
            barrier.wait()
            for j in range(3):
                expected = field["value"] if j == 0 else f"{docs[i].stem} edit {j - 1}"
                window.replace_field_text(field["field_id"], expected, f"{docs[i].stem} edit {j}")

        with ThreadPoolExecutor(2) as pool:
            workers = [pool.submit(edit, i) for i in range(2)]
            while any(not f.done() for f in workers):
                assert snapshot() == before
                time.sleep(0.03)
            for worker in workers:
                worker.result()
        assert snapshot() == before
        for i, win in enumerate(wins):
            wanted = docs[i].stem if i == 2 else f"{docs[i].stem} edit 2"
            assert wanted in [f["value"] for f in NativeWindow(ctl, ctl.title(win)).list_text_fields()]
    finally:
        # Close only the disposable test documents, including any which opened before an error.
        script = """on run paths
            tell application id "com.apple.TextEdit"
                repeat with p in paths
                    close (every document whose path is (contents of p)) saving no
                end repeat
            end tell
        end run"""
        subprocess.run(["osascript", "-e", script, *(str(d.resolve()) for d in docs)], check=True, timeout=20)

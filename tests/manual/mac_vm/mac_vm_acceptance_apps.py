"""Two disposable AppKit apps for mac_vm_acceptance.py. Run only in the test VM."""
from __future__ import annotations

import json
import os
import selectors
import secrets
import signal
import subprocess
import sys
import threading
import time


def stop_with_supervisor(parent):
    # Also bound the lifetime of a child if its supervisor gets SIGKILL.
    deadline = time.monotonic() + 160
    while os.getppid() == parent and time.monotonic() < deadline:
        time.sleep(.25)
    os._exit(1)


def wait_for_release(fd, token, challenge, timeout=20):
    """Wait inside the guest menu callback for its exact one-use release frame."""
    expected = f"release {token} {challenge}\n".encode("ascii")
    received = b""
    deadline = time.monotonic() + timeout
    with selectors.DefaultSelector() as selector:
        selector.register(fd, selectors.EVENT_READ)
        while received != expected:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not selector.select(remaining):
                return False
            chunk = os.read(fd, len(expected) + 1 - len(received))
            received += chunk
            if not chunk or not expected.startswith(received):
                return False
    return True


def app(role, token, hold_shortcut=False):
    import AppKit as A
    import objc

    payload_type = "org.legato.vm-test.drag"
    application = A.NSApplication.sharedApplication()
    application.setActivationPolicy_(A.NSApplicationActivationPolicyRegular)

    def report(event, **data):
        message = dict(role=role, pid=os.getpid(), token=token, event=event, **data)
        os.write(1, (json.dumps(message) + "\n").encode())

    class LegatoVMTestDragSource(A.NSView, protocols=[objc.protocolNamed("NSDraggingSource")]):
        def acceptsFirstMouse_(self, event):
            return True

        def mouseDown_(self, event):
            pass

        def mouseDragged_(self, event):
            if event.type() != A.NSEventTypeLeftMouseDragged:
                return
            item = A.NSPasteboardItem.alloc().init()
            item.setString_forType_(token, payload_type)
            drag = A.NSDraggingItem.alloc().initWithPasteboardWriter_(item)
            icon = A.NSImage.imageNamed_(A.NSImageNameApplicationIcon)
            point = self.convertPoint_fromView_(event.locationInWindow(), None)
            drag.setDraggingFrame_contents_(((point.x - 12, point.y - 12), (24, 24)), icon)
            report("left_mouse_dragged")
            self.beginDraggingSessionWithItems_event_source_([drag], event, self)

        def draggingSession_sourceOperationMaskForDraggingContext_(self, session, context):
            return A.NSDragOperationCopy

    class LegatoVMTestDropTarget(A.NSView):
        def draggingEntered_(self, sender):
            return A.NSDragOperationCopy

        def prepareForDragOperation_(self, sender):
            return sender.draggingPasteboard().stringForType_(payload_type) == token

        def performDragOperation_(self, sender):
            value = sender.draggingPasteboard().stringForType_(payload_type)
            if value != token:
                return False
            self.accepted = True
            report("received_drop")
            return True

        @objc.IBAction
        def confirmDrop_(self, sender):
            event = application.currentEvent()
            if (self.accepted and event is not None and event.type() == A.NSEventTypeKeyDown
                    and event.modifierFlags() & A.NSEventModifierFlagCommand
                    and event.charactersIgnoringModifiers().lower() == "j"):
                if hold_shortcut:
                    self.accepted = False
                    challenge = secrets.token_hex(16)
                    report("shortcut_entered", challenge=challenge)
                    if not wait_for_release(sys.stdin.fileno(), token, challenge):
                        report("shortcut_release_failed")
                        return
                    report("command_j_after_drop", challenge=challenge)
                else:
                    report("command_j_after_drop")

    screen = A.NSScreen.screens()[0]
    visible = screen.visibleFrame()
    width = int(min(320, visible.size.width * 0.38))
    height = int(min(220, visible.size.height * 0.45))
    offset = 0.25 if role == "source" else 0.75
    rect = ((int(visible.origin.x + visible.size.width * offset - width / 2),
             int(visible.origin.y + (visible.size.height - height) / 2)), (width, height))
    window = A.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
        rect, A.NSWindowStyleMaskTitled, A.NSBackingStoreBuffered, False)
    window.setTitle_("Legato drag " + role)
    view_type = LegatoVMTestDragSource if role == "source" else LegatoVMTestDropTarget
    view = view_type.alloc().initWithFrame_(((0, 0), (width, height)))
    view.setWantsLayer_(True)
    color = A.NSColor.systemBlueColor() if role == "source" else A.NSColor.systemGreenColor()
    view.layer().setBackgroundColor_(color.CGColor())
    window.setContentView_(view)
    if role == "target":
        view.accepted = False
        view.registerForDraggedTypes_([payload_type])
        menu = A.NSMenu.alloc().initWithTitle_("Main")
        app_item = A.NSMenuItem.alloc().init()
        menu.addItem_(app_item)
        submenu = A.NSMenu.alloc().initWithTitle_("Fixture")
        app_item.setSubmenu_(submenu)
        item = submenu.addItemWithTitle_action_keyEquivalent_("Confirm drop", "confirmDrop:", "j")
        item.setKeyEquivalentModifierMask_(A.NSEventModifierFlagCommand)
        item.setTarget_(view)
        application.setMainMenu_(menu)
    application.activateIgnoringOtherApps_(True)
    window.makeKeyAndOrderFront_(None)
    window.displayIfNeeded()
    r = window.convertRectToScreen_(view.convertRect_toView_(view.bounds(), None))
    frame = screen.frame()
    identity = {}
    if hold_shortcut:
        identity["boot_id"] = subprocess.check_output(
            ["/usr/sbin/sysctl", "-n", "kern.bootsessionuuid"], text=True, timeout=5).strip()
    report("ready", x=int(r.origin.x + r.size.width / 2 - frame.origin.x),
           y=int(frame.origin.y + frame.size.height - r.origin.y - r.size.height / 2),
           width=int(frame.size.width), height=int(frame.size.height), **identity)
    application.run()


def supervise(token, hold_shortcut=False):
    # The SSH connection owns both processes. EOF, the deadline, and either app
    # crashing all end the fixture without quitting any pre-existing application.
    children = []
    def disconnect(number, _frame):
        raise SystemExit(128 + number)
    for sig in (signal.SIGHUP, signal.SIGTERM):
        signal.signal(sig, disconnect)
    try:
        for role in ("target", "source"):
            args = [sys.executable, "-I", __file__, token, role, str(os.getpid())]
            if hold_shortcut:
                args.append("--hold-shortcut")
            stdin = subprocess.PIPE if hold_shortcut and role == "target" else subprocess.DEVNULL
            children.append(subprocess.Popen(args, stdin=stdin))
        target_pipe = children[0].stdin
        forwarded = 0
        with selectors.DefaultSelector() as selector:
            selector.register(sys.stdin.buffer, selectors.EVENT_READ)
            deadline = time.monotonic() + 150
            while time.monotonic() < deadline and all(p.poll() is None for p in children):
                if not selector.select(0.25):
                    continue
                if target_pipe is None:
                    break
                chunk = os.read(sys.stdin.fileno(), 256)
                if not chunk:
                    break
                forwarded += len(chunk)
                if forwarded > len(f"release {token} ") + 32 + 1:
                    raise RuntimeError("Unexpected extra guest fixture control data")
                os.write(target_pipe.fileno(), chunk)
    finally:
        for child in children:
            if child.stdin is not None:
                child.stdin.close()
        for child in children:
            if child.poll() is None:
                child.terminate()
        for child in children:
            try:
                child.wait(timeout=3)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


if __name__ == "__main__":
    from legato.mac_vm import verify_guest

    verify_guest()
    hold_shortcut = sys.argv[-1] == "--hold-shortcut"
    if hold_shortcut:
        sys.argv.pop()
    if len(sys.argv) == 2:
        supervise(sys.argv[1], hold_shortcut)
    else:
        threading.Thread(target=stop_with_supervisor, args=(int(sys.argv[3]),), daemon=True).start()
        app(sys.argv[2], sys.argv[1], hold_shortcut)

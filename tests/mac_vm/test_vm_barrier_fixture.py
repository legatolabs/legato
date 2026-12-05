"""Hardware-free checks for native callback synchronization in the two-VM fixture."""
import asyncio
import json
import os
from pathlib import Path
import selectors
import subprocess
import sys
import uuid

import pytest

import mac_vm_acceptance as check
import mac_vm_acceptance_apps as apps


class Control:
    def __init__(self):
        self.data = b""

    def write(self, frame):
        self.data += frame

    async def drain(self):
        pass


def guest_messages(stream, boot_ids):
    for pid, role, boot_id in zip((10, 11), ("source", "target"), boot_ids):
        message = dict(event="ready", token="test", role=role, pid=pid, width=800,
                       height=600, x=200 if role == "source" else 600, y=300, boot_id=boot_id)
        stream.feed_data(json.dumps(message).encode() + b"\n")


def test_barrier_release_is_scoped_to_one_observed_callback():
    async def run():
        stream, control = asyncio.StreamReader(), Control()
        guest = check.Witness(stream, "test", control)
        boot_id = uuid.uuid4()
        guest_messages(stream, (str(boot_id).upper(), str(boot_id)))
        await guest.ready(800, 600)
        assert guest.boot_id == str(boot_id)
        with pytest.raises(RuntimeError, match="awaiting release"):
            await guest.release_shortcut()
        assert not control.data
        challenge = "f" * 32
        def emit(event, nonce):
            msg = dict(token="test", role="target", pid=11, event=event, challenge=nonce)
            stream.feed_data(json.dumps(msg).encode() + b"\n")
        emit("shortcut_entered", challenge)
        await guest.expect("target", "shortcut_entered")
        emit("command_j_after_drop", challenge)
        with pytest.raises(RuntimeError, match="matching release"):
            await guest.expect("target", "command_j_after_drop")
        await guest.release_shortcut()
        with pytest.raises(RuntimeError, match="awaiting release"):
            await guest.release_shortcut()
        assert control.data == f"release test {challenge}\n".encode()
        emit("command_j_after_drop", "0" * 32)
        with pytest.raises(RuntimeError, match="matching release"):
            await guest.expect("target", "command_j_after_drop")
        emit("command_j_after_drop", challenge)
        await guest.expect("target", "command_j_after_drop")
    asyncio.run(run())


@pytest.mark.parametrize("bad", ["malformed", None, str(uuid.UUID(int=0)), str(uuid.uuid4())])
def test_unverified_boot_identity_is_refused(bad):
    async def run():
        stream = asyncio.StreamReader()
        guest = check.Witness(stream, "test", Control())
        guest_messages(stream, (str(uuid.uuid4()), bad))
        with pytest.raises(RuntimeError, match="boot"):
            await guest.ready(800, 600)
        assert guest.boot_id is None
    asyncio.run(run())


@pytest.mark.skipif(os.name != "posix", reason="the native fixture runs on macOS")
@pytest.mark.parametrize("frame,close", [
    (b"release test old\n", False), (b"release other abc\n", False),
    (b"rele", True), (b"", True), (b"", False), (b"rel", False),
    (b"release test abc\nextra", False),
])
def test_mismatched_partial_missing_or_expired_release_never_confirms(frame, close):
    r, w = os.pipe()
    with os.fdopen(r, "rb") as reader, os.fdopen(w, "wb", buffering=0) as writer:
        writer.write(frame)
        if close:
            writer.close()
        assert not apps.wait_for_release(reader.fileno(), "test", "abc", timeout=.05)


@pytest.mark.skipif(os.name != "posix", reason="the native fixture uses POSIX pipes")
def test_supervisor_relays_release_to_waiting_target_and_cleans_up(tmp_path):
    tests_dir = Path(apps.__file__).resolve().parent
    dummy = tmp_path / "endpoint.py"
    dummy.write_text(
        "import os, pathlib, sys, time\n"
        f"sys.path.insert(0, {str(tests_dir)!r})\n"
        "from mac_vm_acceptance_apps import wait_for_release\n"
        "if sys.argv[2] == 'target':\n"
        "    print('entered', flush=True)\n"
        "    assert wait_for_release(0, sys.argv[1], 'a' * 32, timeout=5)\n"
        "    print('released', flush=True)\n"
        "time.sleep(30)\n"
    )
    cmd = [sys.executable, "-c", "import sys, mac_vm_acceptance_apps as apps; "
           "apps.__file__ = sys.argv[1]; apps.supervise('test', True)", str(dummy)]
    with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, cwd=tests_dir) as proc:
        try:
            with selectors.DefaultSelector() as watch:
                watch.register(proc.stdout, selectors.EVENT_READ)
                assert watch.select(5) and proc.stdout.readline() == b"entered\n"
                assert not watch.select(.05)
                for piece in (b"release test ", b"a" * 32 + b"\n"):
                    proc.stdin.write(piece)
                    proc.stdin.flush()
                assert watch.select(5) and proc.stdout.readline() == b"released\n"
            proc.stdin.close()
            assert proc.wait(timeout=5) == 0
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=8)

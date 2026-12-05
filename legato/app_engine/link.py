"""The engine's end of the JSON-lines link to the Mac app: events and notifications out, requests answered by
the app's replies (see legato/app_engine/__init__.py for the protocol)."""
from __future__ import annotations

import json
import os
import sys
import threading
from pathlib import Path
from typing import Any

# the app's {"replan": note} reply, as the model reads it (the actions left in its turn did not run)
REPLAN_NOTE = ("The run was paused and the person may have used the computer, so the actions left in your last "
               "reply were not run. {why} Look at this screenshot before you act.")


class Link:
    """JSON lines on the original stdout; anything else the process prints goes to stderr."""

    def __init__(self, out: Any = None, inp: Any = None):
        self.out = out or os.fdopen(os.dup(1), "w", buffering=1)
        self.inp = inp or sys.stdin
        self.lock = threading.Lock()
        self.pending: dict[int, tuple[threading.Event, dict]] = {}
        self._png_requests: set[int] = set()
        self.next_id = 0
        self.closed = False
        self.stopping = False

    def send(self, msg: dict) -> None:
        with self.lock:
            self.out.write(json.dumps(msg, separators=(",", ":")) + "\n")
            self.out.flush()

    def event(self, name: str, **fields) -> None:
        self.send({"type": "event", "event": name, **fields})

    def request(self, method: str, **params) -> dict:
        """Ask the app and wait for its answer. When the app has gone, every question is answered with a stop."""
        done, box = threading.Event(), {}
        with self.lock:
            if self.closed:
                return {"stop": "the Legato app closed"}
            if self.stopping:
                return {"stop": "stopped from the Legato app"}
            self.next_id += 1
            rid = self.next_id
            self.pending[rid] = (done, box)
            if method == "capture" and params.get("kind") == "png":
                self._png_requests.add(rid)
        self.send({"type": "request", "id": rid, "method": method, **params})
        done.wait()
        return box

    def reply(self, msg: dict) -> None:
        rid = msg.get("id")
        with self.lock:
            slot = self.pending.pop(rid, None)
            expects_png = rid in self._png_requests
            self._png_requests.discard(rid)
        if slot:
            slot[1].update(msg)
            slot[0].set()
        elif expects_png and isinstance(msg.get("path"), str):
            # Stop already woke the caller. The engine still owns this temporary file.
            try:
                Path(msg["path"]).unlink(missing_ok=True)
            except OSError as e:
                print(f"legato app-engine: couldn't remove temporary screenshot: {e}", file=sys.stderr)

    def _release(self, why: str) -> None:
        with self.lock:
            slots, self.pending = list(self.pending.values()), {}
        for done, box in slots:
            box["stop"] = why
            done.set()

    def stop(self) -> None:
        self.stopping = True
        self._release("stopped from the Legato app")

    def close(self) -> None:
        self.closed = True
        self._release("the Legato app closed")

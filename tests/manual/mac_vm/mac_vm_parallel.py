"""Verify input in two separate macOS guests while a person types on the host.

See tests/manual/mac_vm/mac_vm_parallel.md for the setup and the operator handoff.
"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
import json
import os
from pathlib import Path
import secrets
import sys
import time

from mac_vm_acceptance import HostTyping, Witness, call, fixture, require
from seat_overlap_client import client


async def both(*calls):
    # Cancel and join siblings on failure, so no action can outlive its worker context.
    tasks = [asyncio.create_task(c) for c in calls]
    try:
        return await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@dataclass
class Guest:
    worker: object
    desktop: str
    witness: Witness

    async def act(self, action, **arguments):
        return await call(self.worker, "desktop_act", desktop_id=self.desktop, action=action, **arguments)

    async def drag_and_select(self):
        source = self.witness.apps["source"]
        target = self.witness.apps["target"]
        await self.act("drag", x=source["x"], y=source["y"], end_x=target["x"], end_y=target["y"])
        await self.witness.expect("source", "left_mouse_dragged")
        await self.witness.expect("target", "received_drop")
        await self.act("click", x=target["x"], y=target["y"])


@asynccontextmanager
async def guest_session(alias):
    env = {k: os.environ[k] for k in ("SSH_AUTH_SOCK",) if k in os.environ}
    async with client(sys.executable, ["-m", "legato", "mcp", "--mac-vm", alias],
                      env=env, timeout=40) as worker:
        opened = (await call(worker, "desktop_open")).structured or {}
        desktop = opened.get("desktop_id")
        require(desktop, "Guest did not return a desktop handle")
        try:
            require(not opened.get("start_error"), "Guest desktop startup failed")
            async with fixture(alias, hold_shortcut=True) as witness:
                await witness.ready(opened["width"], opened["height"])
                yield Guest(worker, desktop, witness)
        finally:
            preceding = sys.exc_info()[1]
            try:
                await call(worker, "desktop_close", desktop_id=desktop)
            except Exception as exc:
                if preceding is None:
                    raise
                print(f"Guest desktop cleanup also failed: {exc}", file=sys.stderr)


async def type_while_both_held(guests, host, signal):
    # The callbacks announce entry and can only report success after this host
    # releases them. No synchronization of clocks across the VMs is necessary.
    await both(*(g.witness.expect("target", "shortcut_entered") for g in guests))
    start = time.monotonic()
    require(host.sample() == 0, "Wait for the bell before typing the host marker")
    keys_before = host.source.key_downs()
    signal()
    await asyncio.wait_for(host.wait_for(lambda n: n == len(host.marker), "Host marker incomplete"), timeout=15)
    matched = host.source.has_marker(host.marker)
    key_delta = host.source.key_downs() - keys_before
    require(matched and key_delta == len(host.marker),
            f"Host marker matched={matched}, expected {len(host.marker)} physical key-downs, observed {key_delta}")
    seconds = time.monotonic() - start
    await both(*(g.witness.release_shortcut() for g in guests))
    await both(*(g.witness.expect("target", "command_j_after_drop") for g in guests))
    return {"host_hid_key_downs": key_delta, "host_marker_characters": len(host.marker),
            "both_native_callbacks_held_s": round(seconds, 3)}


async def exercise(guests, host, signal):
    require(len(guests) == 2, "Two guest sessions are required")
    first, second = (g.witness for g in guests)
    require(first.boot_id and second.boot_id and first.boot_id != second.boot_id,
            "Both SSH aliases must identify independent guest boots")
    require(first.token and second.token and first.token != second.token,
            "Each guest fixture needs a unique drag payload")

    require(host.sample() == 0, "The host document must be empty and focused")
    monitor = asyncio.create_task(host.poll())
    try:
        await both(*(g.drag_and_select() for g in guests))
        # The MCP screenshot can settle before AppKit finishes its menu handler.
        # Collect both native receipts even if both MCP requests return early.
        _, _, report = await both(*(g.act("key", keys="super+j") for g in guests),
                                  type_while_both_held(guests, host, signal))
        host.sample()
        require(host.max_gap <= .5, "Host focus samples stalled for over half a second")
        return {**report, "distinct_guest_boots": True,
                "guests": [{"source_pid": g.witness.apps["source"]["pid"],
                            "target_pid": g.witness.apps["target"]["pid"],
                            "received_own_drop": True, "completed_shortcut": True} for g in guests],
                "host_focus_samples": host.samples, "host_max_sample_gap_s": round(host.max_gap, 3)}
    finally:
        monitor.cancel()
        await asyncio.gather(monitor, return_exceptions=True)


async def run(args):
    from seat_overlap_monitor import _MacSource

    async with AsyncExitStack() as stack:
        guests = []
        for alias in args.mac_vm:
            guests.append(await stack.enter_async_context(guest_session(alias)))
        marker = f"{secrets.randbelow(10**10):010d}"
        print(f"Focus your empty TextEdit document now. At the bell, type {marker} once, without Return.",
              flush=True)
        await asyncio.sleep(8)
        host = HostTyping(_MacSource(args.foreground_document), marker)
        return await exercise(guests, host, lambda: print("\a", end="", flush=True))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mac-vm", nargs=2, required=True, metavar=("ALIAS_A", "ALIAS_B"))
    parser.add_argument("--foreground-document", required=True, type=Path)
    args = parser.parse_args()
    if args.mac_vm[0] == args.mac_vm[1]:
        parser.error("supply two distinct SSH aliases")
    if sys.platform != "darwin":
        parser.error("run this live check on the Mac hosting the two guests")
    try:
        report = asyncio.run(run(args))
    except asyncio.TimeoutError as exc:
        raise SystemExit("Timed out awaiting a guest event, MCP reply or the host marker") from exc
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()

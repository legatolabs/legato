"""Run real cloud tasks on E2B through `legato mcp`, as a coding agent would.

Needs E2B_API_KEY and OPENROUTER_API_KEY. The server's own desktop is this screen (--local) and is never opened:
every task asks for cloud=True. Checks, in order:
  - with no E2B key, the reply says to run `legato setup --cloud`
  - two wait=False tasks run at once, each on its own desktop, and both desktops close when they end
  - desktop_task_stop stops a running task and closes its desktop
  - keep=True keeps a finished task's desktop for desktop_shell, until desktop_close
  - no sandbox started here is left running on E2B
Costs a few minutes of E2B desktop time and a few model calls.

    python tests/manual/cloud/cloud_tasks_live.py [--model qwen/qwen3.8-27b]
"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import asynccontextmanager
import json
import os
import sys
import tempfile
import time

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

TASK = ("Open a terminal on the desktop, type `echo {word} > /tmp/out.txt` and press Enter. "
        "Then answer with just the word {word}.")


def require(condition, message):
    if not condition:
        raise SystemExit(f"FAIL: {message}")
    print(f"ok: {message}", flush=True)


def reply(result) -> dict:
    out = getattr(result, "structured_content", None) or getattr(result, "structuredContent", None) or {}
    if "result" in out and len(out) == 1:
        out = out["result"]
    if not out:
        text = "".join(getattr(c, "text", "") for c in result.content)
        try:
            out = json.loads(text)
        except ValueError:
            out = {"text": text}
    return out if isinstance(out, dict) else {"text": str(out)}


@asynccontextmanager
async def server(env: dict):
    with tempfile.TemporaryDirectory(prefix="legato-cloud-") as home:
        env = {**os.environ, "LEGATO_CONFIG": os.path.join(home, "config.json"), **env}
        params = StdioServerParameters(command=sys.executable, args=["-m", "legato", "mcp", "--local"], env=env)
        async with stdio_client(params) as (r, w), ClientSession(r, w) as session:
            await session.initialize()
            yield session


async def call(session, tool, **args) -> dict:
    return reply(await session.call_tool(tool, args))


async def wait_for(session, task_id, done, limit_s=600) -> dict:
    end = time.monotonic() + limit_s
    while time.monotonic() < end:
        t = await call(session, "desktop_task", task_id=task_id)
        if done(t):
            return t
        await asyncio.sleep(3)
    raise SystemExit(f"FAIL: task {task_id} did not get there in {limit_s} s")


def sandboxes() -> set[str]:
    from e2b_desktop import Sandbox
    found = Sandbox.list()
    items = found.next_items() if hasattr(found, "next_items") else found
    return {s.sandbox_id for s in items}


async def main(model: str) -> None:
    require(bool(os.environ.get("E2B_API_KEY")) and bool(os.environ.get("OPENROUTER_API_KEY")),
            "E2B_API_KEY and OPENROUTER_API_KEY are set")
    before = sandboxes()
    run = {"model": model, "cloud": True, "max_steps": 12, "timeout_s": 300}

    async with server({"E2B_API_KEY": ""}) as s:
        out = await call(s, "desktop_run_task", task="say hi", **run)
        require("legato setup --cloud" in json.dumps(out), "no E2B key: the reply says to run legato setup --cloud")

    async with server({}) as s:
        t0 = time.monotonic()
        a = await call(s, "desktop_run_task", task=TASK.format(word="alpha"), wait=False, **run)
        b = await call(s, "desktop_run_task", task=TASK.format(word="bravo"), wait=False, **run)
        print(f"   started: {a} {b}")
        require(a.get("status") == "running" and b.get("status") == "running" and a["task_id"] != b["task_id"],
                f"two wait=False tasks reply at once ({time.monotonic() - t0:.1f} s): {a.get('task_id')}, {b.get('task_id')}")
        listed = (await call(s, "desktop_tasks"))["tasks"]
        require({x["task_id"] for x in listed} == {a["task_id"], b["task_id"]}, "desktop_tasks lists both")
        ra, rb = [await wait_for(s, x["task_id"], lambda t: t.get("status") != "running") for x in (a, b)]
        for name, r in (("alpha", ra), ("bravo", rb)):
            print(f"   {name}: status={r.get('status')} steps={r.get('steps')} seconds={r.get('seconds')} "
                  f"cost_usd={r.get('cost_usd')} answer={r.get('answer')!r} error={r.get('error')}")
        require(ra.get("status") == "done" and rb.get("status") == "done", "both tasks end done")
        require("alpha" in ra.get("answer", "").lower() and "bravo" in rb.get("answer", "").lower(),
                "each answer is its own task's")
        ids = [x["desktop_id"] for x in (await call(s, "desktop_tasks"))["tasks"]]
        require(len(set(ids)) == 2 and all(ids), f"each ran on its own desktop: {ids}")
        gone = await call(s, "desktop_shell", desktop_id=ids[0], command="echo hi")
        require("hi" not in gone.get("text", json.dumps(gone)).split(), "a finished task's desktop is closed")

        c = await call(s, "desktop_run_task", task=TASK.format(word="charlie"), wait=False, **run)
        await wait_for(s, c["task_id"], lambda t: t.get("desktop_id") or t.get("status") != "running")
        stop = await call(s, "desktop_task_stop", task_id=c["task_id"])
        print(f"   stop: {stop}")
        rc = await wait_for(s, c["task_id"], lambda t: t.get("status") != "running", limit_s=180)
        require(rc.get("status") == "cancelled", f"desktop_task_stop ends the task as cancelled ({rc.get('status')})")

        k = await call(s, "desktop_run_task", task=TASK.format(word="delta"), keep=True, **run)
        require(k.get("status") == "done" and k.get("desktop_id"), f"keep=True returns its desktop ({k.get('status')})")
        shell = await call(s, "desktop_shell", desktop_id=k["desktop_id"], command="cat /tmp/out.txt")
        print(f"   shell: {shell}")
        require("delta" in json.dumps(shell), "the kept desktop has the task's file")
        await call(s, "desktop_close", desktop_id=k["desktop_id"])

    await asyncio.sleep(5)
    left = sandboxes() - before
    require(not left, f"no sandbox left running on E2B ({sorted(left)})")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--model", default="qwen/qwen3.8-27b")
    asyncio.run(main(ap.parse_args().model))

"""Run real browser tasks in parallel on E2B through `legato mcp`, and save each desktop's screenshots.

Needs E2B_API_KEY and OPENROUTER_API_KEY. Every task asks for cloud=True, wait=False, so all of them run at once,
each in Firefox on its own desktop. The sites are public test pages; the logins are the ones they publish.
  - lookup: read a fact off a Wikipedia infobox
  - form: fill in and submit httpbin's order form
  - login: sign in to the-internet.herokuapp.com
  - checkout: sign in to saucedemo.com, buy a backpack and finish the checkout
Prints each task's status, answer, steps, seconds and cost, and checks the answer and that no sandbox is left on
E2B. Screenshots go to --out. Costs a few minutes of E2B desktop time and a few cents of model calls. A free model key can refuse several
tasks' calls at once (HTTP 402); run fewer with --only.

    python tests/manual/cloud/browser_tasks_live.py [--model qwen/qwen3.8-27b] [--out DIR] [--only lookup,form]
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from cloud_tasks_live import call, require, sandboxes, server  # noqa: E402

BROWSER = "In the web browser (start firefox from the shell if none is open), "
TASKS = {
    "lookup": (BROWSER + "go to https://en.wikipedia.org/wiki/Python_(programming_language) and read the infobox. "
               "Answer with only the year Python first appeared.", ("1991",), 20),
    "form": (BROWSER + "go to https://httpbin.org/forms/post. Fill Customer name 'Legato Test', Telephone "
             "'555-0100', E-mail 'test@example.com', pick the Medium size and the Bacon topping, then click Submit "
             "order. Answer with the custname value the result page shows.", ("legato test",), 25),
    "login": (BROWSER + "go to https://the-internet.herokuapp.com/login and log in with username 'tomsmith' and "
              "password 'SuperSecretPassword!'. Answer with the message the page shows after you log in.",
              ("secure area",), 20),
    "checkout": (BROWSER + "go to https://www.saucedemo.com and log in with username 'standard_user' and password "
                 "'secret_sauce'. Add 'Sauce Labs Backpack' to the cart, open the cart, check out with first name "
                 "'Legato', last name 'Test' and postal code '94105', continue, then click Finish. Answer with the "
                 "heading the last page shows.", ("thank you", "complete"), 40),
}


async def screenshot(session, desktop_id: str, path: str) -> None:
    for c in (await session.call_tool("desktop_screenshot", {"desktop_id": desktop_id})).content:
        if getattr(c, "type", "") == "image":
            with open(path, "wb") as f:
                f.write(base64.b64decode(c.data))


async def main(model: str, out: str, only: list[str]) -> None:
    require(bool(os.environ.get("E2B_API_KEY")) and bool(os.environ.get("OPENROUTER_API_KEY")),
            "E2B_API_KEY and OPENROUTER_API_KEY are set")
    os.makedirs(out, exist_ok=True)
    before = sandboxes()
    tasks = {n: TASKS[n] for n in only}
    results: dict[str, dict] = {}
    async with server({}) as s:
        t0 = time.monotonic()
        ids = {}
        for name, (task, _, steps) in tasks.items():
            r = await call(s, "desktop_run_task", task=task, model=model, cloud=True, wait=False, keep=True,
                           max_steps=steps, timeout_s=600)
            ids[name] = r["task_id"]
        require(len(ids) == len(tasks), f"{len(ids)} tasks started in {time.monotonic() - t0:.1f} s")
        poll = 0
        while len(results) < len(ids):
            await asyncio.sleep(6)
            poll += 1
            for name, task_id in ids.items():
                if name in results:
                    continue
                t = await call(s, "desktop_task", task_id=task_id)
                if t.get("status") != "running":
                    results[name] = t
                elif t.get("desktop_id"):
                    await screenshot(s, t["desktop_id"], os.path.join(out, f"{name}_{poll:02d}.png"))
        for name, r in results.items():
            if r.get("desktop_id"):
                await screenshot(s, r["desktop_id"], os.path.join(out, f"{name}_final.png"))
                await call(s, "desktop_close", desktop_id=r["desktop_id"])
    for name, r in results.items():
        print(f"   {name}: status={r.get('status')} steps={r.get('steps')} seconds={r.get('seconds')} "
              f"cost_usd={r.get('cost_usd')} answer={r.get('answer')!r} error={r.get('error')}", flush=True)
    await asyncio.sleep(5)
    left = sandboxes() - before
    passed = [n for n, r in results.items() if r.get("status") == "done"
              and any(w in str(r.get("answer", "")).lower() for w in tasks[n][1])]
    print(f"   screenshots: {out}")
    require(not left, f"no sandbox left running on E2B ({sorted(left)})")
    require(len(passed) == len(tasks), f"every task ends done with the right answer ({sorted(passed)})")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--model", default="qwen/qwen3.8-27b")
    ap.add_argument("--out", help="where screenshots go (default: a new temporary directory)")
    ap.add_argument("--only", default=",".join(TASKS), help="comma-separated task names")
    a = ap.parse_args()
    asyncio.run(main(a.model, a.out or tempfile.mkdtemp(prefix="legato-browser-tasks-"), [n.strip() for n in a.only.split(",") if n.strip()]))

"""desktop_run_task: a whole task handed to Legato's own agent, with the requirements it must meet."""
from __future__ import annotations

import inspect
import logging
import subprocess
import threading
import time
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from legato import agent as agentmod
from legato import config
from legato.agent import ANSWER_NOTE
from legato.desktops.local import LocalEnv
from legato.desktops.page import current_page
from legato.loop.harness import RunResult, _Limits
from legato.mcp_server import handoffs
from legato.mcp_server.base import (_LOOKS, NEW_MCP, RUN_RETURN, Image, TasksOutput, ToolError, _cancellable_tool,
                                    _said, run_result, to_image)
from legato.mcp_server.state import Desktops
from legato.mcp_server.tasks import RUNNING, Task, outcome, status_of


# Added to a cloud task the person walked away from: its answer's first sentence is what the notification shows
OUTCOME_NOTE = ("\n\nStart your final text with one short sentence giving the outcome; if anything is missing, say that "
                "first.")


def _task_result(res: RunResult, img: Any, desktop_id: str | None = None, page: str = "") -> Any:
    answer = (f"answer: {res.answer}\n" if res.answer else "") + (f"page: {page}\n" if page else "")
    desktop = f"desktop_id: {desktop_id}\nCall desktop_close after collecting your results.\n" if desktop_id else ""
    text = f"status: {res.status}\n" + desktop + answer + res.report() + "\nactions: " + "; ".join(res.actions[-20:])
    if img is None and (res.done or res.failed):      # any other status says itself what went wrong
        text += "\n(no final screenshot: the desktop did not give one)"
    cost = (getattr(res, "usage", None) or {}).get("cost_usd")
    out = {"status": res.status, "answer": res.answer, "seconds": round(res.wall_s, 2), "steps": res.steps,
           "error": res.error, "cost_usd": round(cost, 6) if cost else None,
           "stats": dict(getattr(res, "stats", None) or {})}
    if desktop_id:
        out["desktop_id"] = desktop_id
    if page:
        out["page"] = page
    if res.requirements:
        items = [{k: str(r.get(k) or "") for k in ("id", "text", "status", "evidence", "cancelled_by")} |
                 {"values": dict(r.get("values") or {})} for r in res.requirements]
        unverified = [r["id"] for r in items if r["status"] not in ("verified", "cancelled")]
        out.update(requirements=items, refused_done=res.refused_done, unverified=unverified)
        text += (f"\nrefused done: {res.refused_done}\nunverified: {', '.join(unverified) or 'none'}" +
                 "".join(f"\n- {r['id']} [{r['status']}] {r['text']}" + (f" (evidence: {r['evidence']})" if
                         r["evidence"] else "") for r in items))
    return run_result(text, img, out)


def seed_requirements(items: list[str | dict] | None) -> list[dict]:
    """desktop_run_task's requirements as items for legato.requirements: a string is an item's text, with ids R1, R2,
    ... where none is given."""
    out = []
    for i, r in enumerate(items or [], 1):
        r = {"text": r} if isinstance(r, str) else dict(r) if isinstance(r, dict) else None
        if r is None or not str(r.get("text") or r.get("id") or "").strip():
            raise ToolError(f"requirement {i} needs a text: a string, or an object with id, text and values")
        r.setdefault("id", f"R{i}")
        r["id"] = str(r["id"] or f"R{i}")
        out.append(r)
    if len({r["id"] for r in out}) != len(out):
        raise ToolError("two requirements have the same id")
    return out


def no_key(choice: Any = None) -> str:
    """desktop_run_task's message when it has no model key: an MCP client starts the server with its own
    environment, often without the shell's keys, so "run legato setup" alone misleads. With the model that was
    chosen (a legato.config.Choice): the key it needs, and the providers this server has a key for, by name."""
    direct = "To use this desktop with your own model, call desktop_open (or reuse its desktop_id) and desktop_act."
    if choice is not None and config.is_claude_code(choice.base_url):
        return f"{direct} No model for desktop_run_task: {choice.missing()}"
    if choice is None or not choice.key_env:
        return (f"{direct} No model for desktop_run_task: no model key in this server's environment: add it (OPENROUTER_API_KEY, "
                "ANTHROPIC_API_KEY, OPENAI_API_KEY or another provider's) to your MCP client's `env` for this server, "
                "or run `legato setup` to save one")
    name = config.provider_name(choice.provider) or choice.base_url
    save = (f"legato setup --add-key {choice.provider}" if choice.provider in config.KEYED and choice.cfg.model
            else "legato setup")
    has = [p for p in choice.cfg.keys_found() if p != choice.provider]
    return (f"{direct} No model for desktop_run_task: no key for {name} ({choice.model}) in this server's environment: add "
            f"{choice.key_env} to your MCP client's `env` for this server, or run `{save}` to save one"
            + (f". It has a key for: {', '.join(has)}" if has else ""))


def register(srv: Any, st: Desktops, *, first_call: str, max_requests_per_task: int | None) -> None:
    """desktop_run_task, and desktop_task, desktop_tasks and desktop_task_stop for the tasks it starts with wait=False.
    It opens a desktop with st.open and closes it with st.close when it was not given one."""
    keep, get, shot, background, tasks = st.keep, st.get, st.shot, st.background, st.tasks
    record, image_format, allowed_apps = st.record, st.image_format, st.allowed_apps

    def desktop_run_task(task: str, desktop_id: str | None = None, model: str | None = None,
                         provider: str | None = None, base_url: str | None = None, api_key_env: str | None = None,
                         max_steps: int = 40, timeout_s: float | None = None, max_requests: int | None = None,
                         requirements: list[str | dict] | None = None, cloud: bool = False,
                         wait: bool = True, keep: bool = False, user_agreed: bool = False) -> Any:
        """Delegate a computer-use task to Legato's agent to operate an app, fill a form or verify a GUI workflow.
        Pass the task in plain language and an existing desktop_id to continue there. Without one, a successful
        sandbox run returns a new desktop_id. Use it to collect files or continue working, then call desktop_close.
        Local desktops opened for the task close automatically. The reply includes status, answer, report and final screen.
        Uses the configured model by default. To name one, claude-... uses Anthropic (Claude Code when that is
        configured), gpt-... uses OpenAI and vendor/model uses OpenRouter. provider, base_url and api_key_env
        override the connection.
        timeout_s includes desktop startup. max_requests limits model HTTP attempts including retries.
        requirements: what must be true at the end, as strings or {id, text, values} with the exact strings it turns
        on (a name, a figure, a file name). The agent keeps them (with a planner or plan mode it cannot finish while one
        is unverified), and the reply gives each one's status and evidence, refused_done and the unverified ids.
        cloud=True runs the task in a fresh cloud desktop (E2B, or the sandbox legato mcp --cloud names) whatever this server's desktop is, without a desktop_id.
        wait=False starts the task and replies at once with its task_id, so you keep working: desktop_task(task_id)
        gives its status, and the reply above when it ends; desktop_task(task_id, wait=True) replies only then;
        desktop_task_stop(task_id) stops it.
        When a cloud task ends on a web page, the reply has its address as page: give the user that link with the answer.
        A cloud=True desktop closes when its task ends; keep=True keeps it after a successful run, with its desktop_id.
        user_agreed=True: only when a cloud task failed and the user then said yes to using their own computer."""
        start = time.monotonic()
        seeded = seed_requirements(requirements)
        if max_requests_per_task is not None:
            max_requests = max_requests_per_task if max_requests is None else min(max_requests, max_requests_per_task)
        try:
            limits = _Limits(timeout_s, threading.Event(), max_requests=max_requests)
        except ValueError as e:
            raise ToolError(str(e)) from None
        initial = RunResult(task)
        if cloud and desktop_id:
            raise ToolError("cloud=True opens a fresh cloud desktop: leave out desktop_id, or pass cloud=False to "
                            "continue on that desktop")
        if cloud and allowed_apps is not None:
            raise ToolError("this server works only in its allowed apps, so cloud=True is off")
        if desktop_id:
            get(desktop_id)
        try:
            choice = config.resolve(model or None, provider=provider or None, base_url=base_url or None,
                                    api_key_env=api_key_env or None)
        except ValueError as e:                 # nothing set up, an unknown provider, a server with no model named
            raise ToolError(no_key() if "legato setup" in str(e) else f"no model for desktop_run_task: {e}") from None
        if choice.missing():
            raise ToolError(no_key(choice))
        if desktop_id and (busy := [t for t in tasks.running() if t.desktop_id == desktop_id]):
            raise ToolError(f"task {busy[0].id} is running on desktop {desktop_id}: wait for it with desktop_task, "
                            "or stop it with desktop_task_stop")
        if wait:
            return execute(task, desktop_id, cloud, choice, max_steps, limits, start, seeded, initial,
                           keep_desktop=keep or not cloud)
        return start_task(task, desktop_id, cloud, choice, max_steps, limits, start, seeded, initial,
                          keep_desktop=keep or not cloud)

    def execute(task: str, desktop_id: str | None, cloud: bool, choice: Any, max_steps: int, limits: _Limits,
                *rest: Any, **options: Any) -> Any:
        """run_checked, remembering a cloud task that fails: the next one here then needs the person's yes."""
        def run() -> Any:
            return run_checked(task, desktop_id, cloud, choice, max_steps, limits, *rest, **options)
        if not cloud:
            return run()
        return st.consent.cloud_task(run, lambda reply: (status_of(reply), outcome(reply)[1]), limits.cancel.is_set)

    def run_checked(task: str, desktop_id: str | None, cloud: bool, choice: Any, max_steps: int, limits: _Limits,
                start: float, seeded: list[dict], initial: RunResult,
                on_open: Any = None, keep_desktop: bool = True, note: str = "", shots: Any = None) -> Any:
        """Run the task desktop_run_task checked, on desktop_id or a desktop it opens. on_open(desktop_id): once
        the desktop is open. keep_desktop: a sandbox it opened stays open after a done run, with its desktop_id.
        note: added to the task for the model. shots: takes each turn's screenshot."""
        if limits.hit(initial):
            initial.wall_s = time.monotonic() - start
            return _task_result(initial, None)
        close_after = not desktop_id
        if close_after:
            try:
                first = st.open_cloud() if cloud else st.open()
            except (OSError, RuntimeError, subprocess.SubprocessError, ToolError):
                if limits.hit(initial):
                    initial.wall_s = time.monotonic() - start
                    return _task_result(initial, None)
                raise
            desktop_id = (first.content[0].text if NEW_MCP else first[0]).split()[1].rstrip(":")
        if on_open is not None:
            on_open(desktop_id)
        try:
            if limits.hit(initial):
                initial.wall_s = time.monotonic() - start
                d = get(desktop_id)
                return _task_result(initial, to_image(d["png"], image_format, desktop=d))
            env = get(desktop_id)["env"]
            new_sandbox = close_after and (cloud or background is None) and not isinstance(env, LocalEnv)
            res, img = run_task(desktop_id, task, choice, max_steps, limits, start, seeded, note, shots)
            if allowed_apps is not None:        # the app in front may be one the client is not allowed to see
                res.stats["per_app_s"] = {}
            page = current_page(env) if cloud and img is not None else ""
            if new_sandbox and res.status == "done" and keep_desktop:
                result = _task_result(res, img, desktop_id, page)
                close_after = False             # the client now has the ID it needs to retrieve files and close
                return result
            return _task_result(res, img, page=page)
        finally:
            if close_after:
                st.close(desktop_id)

    def run_task(desktop_id: str, task: str, choice: Any, max_steps: int, limits: _Limits,
                 start: float, seeded: list[dict] | None = None, note: str = "",
                 shots: Any = None) -> tuple[RunResult, Image | None]:
        d = get(desktop_id)
        # A restricted server delegates with the same window actions as its MCP client.
        options = {"tools": []} if allowed_apps is not None else {}
        try:
            agent = agentmod.agent_for(d["env"], model=choice.model, base_url=choice.base_url, api_key=choice.key,
                              cfg=choice.cfg, **options)
        except ValueError as e:
            raise ToolError(f"no model for desktop_run_task: {e}") from None
        if choice.key_source and hasattr(agent.client, "key_source"):  # named if the server refuses the key
            agent.client.key_source = choice.key_source
        env = d["env"]
        extra: dict[str, Any] = {}
        if seeded:
            extra["requirements"] = seeded
            if getattr(agent, "planner", None) is None and not getattr(agent, "plan_mode", False):
                # this loop does not show the list at each call: the agent reads it in the task
                task += "\n\nRequirements:\n" + "\n".join(f"- {r['id']}: {r.get('text') or ''}" + (
                    f" ({', '.join(f'{k}={v}' for k, v in r['values'].items())})"
                    if isinstance(r.get("values"), dict) and r["values"] else "") for r in seeded)
        with ExitStack() as recording:
            record_dir, on_step = None, None
            if record or shots is not None:
                record_dir = recording.enter_context(TemporaryDirectory(dir=Path(record) / desktop_id if record else None))

                def on_step(turn, actions, timing):
                    path = timing.get("screenshot")
                    if path and shots is not None:
                        shots.append(Path(path).read_bytes())       # before keep moves it
                    keep(desktop_id, "run_step", Path(path) if path else None, turn=turn,
                         actions=[a.describe() if a else "screenshot" for a in actions],
                         seconds={k: round(v, 3) for k, v in timing.items() if isinstance(v, float)})
            res = agent.run(task + ANSWER_NOTE + note, env, max_steps=max_steps, on_step=on_step, raise_desktop_errors=False,
                            timeout_s=limits.remaining(), record_dir=record_dir,
                            max_requests=limits.budget.maximum if limits.budget is not None else None,
                            cancel=limits.cancel, **extra)
        res.wall_s = time.monotonic() - start
        if res.status == "timeout" and limits.timeout_s is not None:
            res.error = f"the run's time limit ({limits.timeout_s:g} s) ran out"
        try:
            img = shot(d)
        except Exception as e:  # noqa: BLE001 - the desktop may be gone: what the run found is kept
            logging.getLogger(__name__).warning("no final screenshot of desktop %s: %s", desktop_id, e)
            img = None
        keep(desktop_id, "run_task", d.get("png") if img is not None else None, task=task, model=agent.model,
             status=res.status, done=res.done, actions=res.actions[-50:])
        return res, img

    def start_task(task: str, desktop_id: str | None, cloud: bool, choice: Any, max_steps: int, limits: _Limits,
                   start: float, seeded: list[dict], initial: RunResult, keep_desktop: bool) -> Any:
        """desktop_run_task(wait=False): the task on a thread, and its task_id at once."""

        def run(t: Task) -> Any:
            return execute(task, desktop_id, cloud, choice, max_steps, limits, start, seeded, initial,
                           on_open=lambda did: setattr(t, "desktop_id", did), keep_desktop=keep_desktop,
                           note=OUTCOME_NOTE if cloud else "",
                           shots=t.shots if cloud and handoffs.FOLDER.is_dir() else None)

        def failed(t: Task, e: BaseException) -> Any:
            res = RunResult(task, status="error", error=t.error, wall_s=time.monotonic() - start)
            return _task_result(res, None)
        t = tasks.start(task, run, failed, cancel=limits.cancel, desktop_id=desktop_id, cloud=cloud)
        return running(t, started=True)

    def running(t: Task, started: bool = False) -> Any:
        """The reply for a task that has not ended. started: the reply that starts it, which alone says how to be
        told its result: a client that asks again has its own way."""
        out = {"status": RUNNING, "answer": "", "seconds": t.seconds, "steps": 0, "error": None, "cost_usd": None,
               "stats": {}, "task_id": t.id}
        desk = ""
        if t.desktop_id:
            out["desktop_id"] = t.desktop_id
            desk = f"desktop_id: {t.desktop_id} (desktop_screenshot shows it as the task runs)\n"
        how = ("It runs while you work: desktop_task gives its status, and its result when it ends; desktop_task_stop "
               "stops it.")
        if started:
            how = (f"Task {t.id} started. It runs while you work. To get its result without being asked, start a "
                   f'background agent now whose only job is to call desktop_task(task_id="{t.id}", wait=true) and '
                   "report what it returns, then go back to what you were doing. With no background agents, "
                   "desktop_task(task_id) gives its status, and its result when it ends. desktop_task_stop stops it.")
        return run_result(f"status: {RUNNING}\ntask_id: {t.id}\n{desk}{how}", None, out)

    def desktop_task(task_id: str, wait: bool = False) -> Any:
        """A task desktop_run_task(wait=False) started. While it runs: status running, its seconds so far and, once
        its desktop is open, the desktop_id (desktop_screenshot shows it). When it has ended: the reply
        desktop_run_task gives. wait=True replies only when the task has ended, with that reply: a background agent
        that makes this call brings the result back without polling."""
        t = tasks.get(task_id)
        if wait:
            from anyio.from_thread import check_cancelled
            while not t.done.wait(0.25):
                check_cancelled()                  # the client gave up on this call; the task runs on
        return running(t) if t.status == RUNNING else t.reply

    def desktop_tasks() -> TasksOutput:
        """Every task desktop_run_task(wait=False) started on this server, oldest first: task_id, task, status,
        seconds, desktop_id and, for a task that could not run, its error."""
        return {"tasks": [t.summary() for t in tasks.all()]}

    def desktop_task_stop(task_id: str) -> str:
        """Stop a task desktop_run_task(wait=False) started. It ends before its next model call with status
        cancelled, and a desktop it opened closes."""
        t = tasks.stop(task_id)
        if t.status != RUNNING:
            return f"task {t.id} has already ended: {t.status}"
        return (f"stopping task {t.id}: it ends before its next model call with status cancelled, and a desktop it "
                "opened closes; desktop_task gives its result")

    desktop_run_task.__annotations__["return"] = RUN_RETURN
    desktop_task.__annotations__["return"] = RUN_RETURN
    srv.tool(description=f"{first_call}\n{inspect.getdoc(desktop_run_task)}")(st.consent.tool(
        _said(desktop_run_task), lambda a: None if a["cloud"] or a["desktop_id"] else a["task"]))
    srv.tool(**_LOOKS)(_cancellable_tool(desktop_task))   # off the server's loop: it can wait for a whole task
    srv.tool(**_LOOKS)(desktop_tasks)
    srv.tool()(desktop_task_stop)

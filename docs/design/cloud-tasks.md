# Design: cloud tasks from a coding agent

Status: proposed. Scope: `legato mcp` only. The Mac app comes later.

## Problem

Running a GUI task in a cloud desktop while you keep working in your coding agent takes too many steps today:

1. **The key.** E2B needs `E2B_API_KEY`, and many MCP clients don't pass your shell's environment to the server,
   so the key also has to go in each client's config.
2. **The desktop type.** A server gets one desktop type for its whole life (`--sandbox`, or `legato setup --desktop`).
   A server on your screen or a Mac app's window can't also start a cloud desktop.
3. **Waiting.** `desktop_run_task` returns only when the task ends, so the agent waits too. Codex stops any MCP call
   after 60 seconds by default, which is shorter than most GUI tasks.
4. **Cleanup.** A sandbox that finished its task stays open (and billing) until `desktop_close` or the server exits.

## Goal

Save the E2B key once. After that, one tool call starts a task in a fresh cloud desktop and returns right away. The
agent keeps working, checks on the task later and gets its result. The desktop closes when the task ends.

```text
$ legato setup --cloud                   # once, in a terminal: asks for the E2B key and saves it

desktop_run_task(task="...", cloud=True, wait=False)  -> task_id
desktop_tasks()                                       -> every task: status, seconds, desktop
desktop_task(task_id)                                 -> status; when finished, the same reply desktop_run_task gives
desktop_task_stop(task_id)                            -> ends the task and closes its desktop
```

## Design

### The E2B key

- `legato setup --cloud` asks for the key without echoing it, or reads it from stdin with `--api-key -`. It saves the
  key as `e2b_api_key` in Legato's config file, which only you can read, as setup does for model keys. The saved model
  and desktop stay as they are.
- `providers.e2b` uses `E2B_API_KEY` when it is set, else the saved key. With neither, it fails before calling E2B and
  says to run `legato setup --cloud` in a terminal.
- No MCP tool takes the key. A key passed as a tool argument goes through the model's context and the client's logs.

### A cloud desktop per task

- `desktop_run_task(cloud=True)` opens a fresh desktop from the server's cloud factory (E2B by default) whatever
  desktop the server was started with. `legato mcp --cloud SPEC` picks another sandbox (`docker`, or your own such
  as Daytona as `path/to/file.py:function`), and `build_server(cloud_factory=...)` sets it, which is how tests use a
  fake one.
- `cloud=True` can't be combined with a `desktop_id`: a task continues on the desktop it is given.

### Tasks that don't wait

- `desktop_run_task(wait=False)` checks the arguments and the model as it does today, then runs the task on a thread
  of the server and returns `task_id` at once. The run is the same code as `wait=True`, so results, limits and
  requirements don't change.
- A task is kept in the server's memory: `running`, then the run's status (`done`, `failed`, `timeout`, `cancelled`,
  `error`, ...). `desktop_task` returns the finished task's full reply, with its final screen.
- `desktop_task_stop` sets the run's cancel event (`Harness.run(cancel=...)`). The run ends before its next model call
  with status `cancelled`, and the desktop it opened closes.
- `wait=True` stays the default, so existing clients see no change.

### Limits and cleanup

- At most 5 tasks that don't wait run at once (`legato mcp --max-tasks N`). Starting one more fails with a message
  that names the running tasks, so the agent can wait or stop one. Each E2B plan also limits how many desktops run at
  once.
- A cloud task's desktop closes when its task ends, done or not. `keep=True` keeps it open after a successful run,
  and the reply gives its `desktop_id` for `desktop_shell` and `desktop_close`.
- When the server exits (the client closed, SIGTERM or SIGHUP), its running tasks stop and their desktops close, as
  open desktops do today. Tasks that outlive the client need a separate process and are out of scope.

### Live view

- Later. E2B's stream link opens view only, but that is the viewer's setting: the desktop still takes input from
  anyone with the link. A link needs a stream that refuses viewer input (x11vnc `-viewonly`) and a test against a
  real E2B desktop. Until then, `desktop_screenshot` on a task's `desktop_id` shows how it is going.

### Codex

- `legato setup --mcp codex` also writes `tool_timeout_sec = 3600` on Legato's server, so a `wait=True` task runs as
  long as an E2B desktop lives by default (an hour). A `wait=False` call returns at once either way.

## Why not MCP's own tasks

MCP has a tasks extension (`io.modelcontextprotocol/tasks`) where the client moves a long call to the background.
Few clients support it yet (Claude Code's terminal does, Codex and Cursor don't), and the Python MCP library Legato
uses doesn't serve it. Plain tools work in every client today. Once the library supports the extension,
`desktop_run_task` can offer it to clients that ask, and the tools above stay.

## Out of scope

- Desktops hosted by Legato instead of the customer's own E2B account.
- Tasks that keep running after the coding agent closes.
- The Mac app.

## Changes, in order

Each is a separate pull request:

1. This document.
2. The E2B key: `e2b_api_key` in `legato/config.py`, `providers.e2b` using it, `legato setup --cloud`.
3. Codex: `tool_timeout_sec` from `legato setup --mcp codex`.
4. `desktop_run_task(cloud=True)` and `build_server(cloud_factory=...)`.
5. `wait=False`, `desktop_task`, `desktop_tasks` and `desktop_task_stop` (`legato/mcp_server/tasks.py`).
6. The 5-task limit, closing a cloud task's desktop when it ends (`keep=True`).

## Tests

`pytest -q` needs no network, model or sandbox, so the tests use a fake cloud factory and a scripted model:

- Unit: the saved key and which key wins, the missing-key message, `setup --cloud` (prompt and stdin), Codex's
  `tool_timeout_sec`, the task registry's states, the limit, stop, and closing on success, failure, stop and exit.
- Integration, through the MCP server's tools: several tasks at once on fake cloud desktops (start, list, poll,
  results, stop, every desktop closed at the end), and the same on Docker desktops when `LEGATO_TEST_DOCKER_IMAGE`
  is set.
- A real E2B run comes later.

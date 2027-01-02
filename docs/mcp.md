# Computer use in Claude Code, Codex, opencode and Cursor

Legato gives your coding agent a desktop. Ask it to operate an app, fill a form, or check what a window shows.

## Try a first task in Claude Code

```bash
curl -LsSf https://legato.computer/install.sh | sh      # Windows: irm https://legato.computer/install.ps1 | iex
```

It installs Legato and adds it to Claude Code and the other coding agents found here. By hand:
`uv tool install legatolabs`, then `legato setup --mcp claude`.

No API key is needed: Claude drives the desktop with its own model.

Start a new session, check that `/mcp` lists **legato**, then ask *“Open example.com in a browser window and tell me the page's title.”* Look for a Legato tool call and the answer **Example Domain**.

The server recommends `desktop_run_task` first when its configured model is available. Claude passes the goal in one call and gets the answer and final screen. Without a Legato model, Claude uses `desktop_open` and `desktop_act` with its own model. Registering the server works either way. To turn on delegation, run `legato setup` and reconnect Claude. For a particular Mac background app, the client can open that app first and delegate on its ID.

## Choose a desktop

The server uses the desktop saved by `legato setup`. With no saved choice, macOS uses a background window and Windows or Linux uses your real screen.

- **In the background on your Mac:** your agent works in one app's window (`desktop_open(app="Safari", url=...)`,
  default Safari) without moving your pointer or taking the screen, so you keep working
  ([what it can and can't do](sandboxes.md#in-the-background-while-you-keep-working-macos)).
- **Limit background access to specific apps.** Start the server with
  `legato mcp --background --allow-app TextEdit --allow-app Safari`.
  Each entry takes an installed app name or a bundle identifier such as `com.apple.Safari`. The server resolves
  configured names at startup. Opening a desktop without an app uses the first entry, including when
  `desktop_run_task` opens its own desktop. This server offers window actions and reading, and disables its shell.
  The list controls which apps Legato targets. A permitted app can still access its files and accounts or open a
  link in another app.
- **A macOS VM on your Mac (experimental):** `legato mcp --mac-vm legato-guest` drives a local macOS guest over SSH.
  The agent gets a whole Mac desktop and you keep yours ([setup](guides/mac-vm.md)).
- **A desktop container:** needs only Docker. The agent gets its own Linux desktop with a terminal and Firefox, and
  can't touch your screen. Apps on your machine are at `http://host.docker.internal:PORT` inside it.
- **Your own screen:** macOS, Windows, or Linux on X11. The agent moves your real mouse and keyboard; move the mouse
  into a corner of the screen to stop it.
- **Your sandbox:** a few lines of Python that start it and run a command in it ([how](sandboxes.md)).
- **Headless or cloud:** use Docker, E2B, or a custom sandbox. A local Linux screen needs an X11 session.

To save a Docker desktop for Claude Code, start Docker and run `legato setup --yes --desktop docker --mcp claude`. Reconnect the client for the new desktop to take effect. To configure the server by hand, register just the command you want:

```bash
claude mcp add legato -s user -- legato mcp                          # saved desktop
claude mcp add legato -s user -- legato mcp --sandbox docker         # separate Linux desktop
claude mcp add legato -s user -- legato mcp --local                  # whole screen
claude mcp add legato -s user -- legato mcp --sandbox my_desktop.py:desktop
```

**No prompt per action.** `legato setup --mcp claude` and `--mcp codex` also let the client call Legato's tools
without asking each time: the `mcp__legato` rule in `~/.claude/settings.json` (`permissions.allow`) and
`default_tools_approval_mode = "approve"` on Codex's legato server. Without them, Claude Code asks before every
click, and `claude -p` and `codex exec` refuse the tools. `legato setup --no-allow` leaves the client asking.
The Kiro link below sets `"autoApprove": ["*"]` for the same reason.
To undo, delete those lines. On your own screen, Legato still refuses risky shell commands unless the server
runs with `--yes`.

## Connect another client

- **Codex, opencode or Cursor:** run `legato setup --mcp codex`, `--mcp opencode` or `--mcp cursor`. For Codex, setup also forwards `DISPLAY` and `XAUTHORITY` (`env_vars`), which Codex otherwise withholds from MCP servers, so Legato can see a Linux screen. It also sets `tool_timeout_sec = 3600`, since Codex otherwise ends an MCP call after 60 seconds, before most GUI tasks finish. Run it outside Codex's sandbox, which can't write `~/.codex`.
- **Claude Desktop:** `legato setup --mcp claude-desktop` uses the saved desktop or the OS default. If you install the [Claude Desktop extension](https://github.com/legatolabs/legato/releases/latest/download/legato.mcpb) instead, its own desktop setting defaults to Docker. Start Docker, or choose `local` for your whole screen or `e2b` for a cloud desktop.
- **Claude Code plugin:** `/plugin install legato --marketplace legatolabs/legato` adds the server, with the desktop `legato setup` saved as above, and three skills, including `test-your-app`: after changing an app, Claude opens it and checks the change works.
- **One click:** [![Add to Cursor](https://cursor.com/deeplink/mcp-install-dark.svg)](https://cursor.com/link/mcp/install?name=legato&config=eyJjb21tYW5kIjoidXZ4IiwiYXJncyI6WyItLWZyb20iLCJsZWdhdG9sYWJzW21jcF0iLCJsZWdhdG8iLCJtY3AiXX0%3D) [![Install in VS Code](https://img.shields.io/badge/VS_Code-Install_Legato-0098FF?logo=visualstudiocode&logoColor=white)](https://vscode.dev/redirect?url=vscode%3Amcp%2Finstall%3F%257B%2522name%2522%253A%2522legato%2522%252C%2522type%2522%253A%2522stdio%2522%252C%2522command%2522%253A%2522uvx%2522%252C%2522args%2522%253A%255B%2522--from%2522%252C%2522legatolabs%255Bmcp%255D%2522%252C%2522legato%2522%252C%2522mcp%2522%255D%257D) [![Add to Kiro](https://kiro.dev/images/add-to-kiro.svg)](https://kiro.dev/launch/mcp/add?name=legato&config=%7B%22command%22%3A%22uvx%22%2C%22args%22%3A%5B%22--from%22%2C%22legatolabs%5Bmcp%5D%22%2C%22legato%22%2C%22mcp%22%5D%2C%22disabled%22%3Afalse%2C%22autoApprove%22%3A%5B%22*%22%5D%7D)
  These run `legato mcp` with `uvx`, so they need [uv](https://docs.astral.sh/uv/), and use the desktop `legato setup`
  saved, as above.
- **Other clients:** the server speaks MCP over stdio. `legato setup` writes the command with its full path, so the
  client finds it whatever its `PATH`; on Windows it is this Python with `-m legato`:

  ```json
  {"mcpServers": {"legato": {
    "command": "C:\\Program Files\\Python312\\python.exe", "args": ["-m", "legato", "mcp"],
    "env": {"OPENROUTER_API_KEY": "sk-or-..."}}}}
  ```

  On macOS and Linux, `"command": "legato", "args": ["mcp"]` with `legato` on the `PATH`, and the same arguments as
  above. `env` is for `desktop_run_task`'s model keys when `legato setup` saved none: many clients start the server
  without your shell's environment ([Any model, your keys](#any-model-your-keys)). For E2B, `legato setup --cloud`
  saves the key, so it needs no `env`.

## Retrieve a sandbox export

After a successful `desktop_run_task` that opened its own sandbox, the reply includes a `desktop_id` in the text report and, for clients that support it, in structured content. Use that ID on the same MCP server to continue the task or retrieve a file before closing the desktop.

For example, if the task saved a small text export at `/tmp/report.txt`, the client can call these tools with the returned ID:

```text
desktop_shell(desktop_id=ID, command="cat /tmp/report.txt")
desktop_close(desktop_id=ID)
```

The shell reply contains the text. For a large or binary export, write to a [mounted Docker directory](guides/desktop-apps.md) or the sandbox provider’s persistent storage. Shell output is limited. A retained cloud desktop may still incur provider charges until you close it or it expires. A normal MCP server exit releases remaining desktops.

When the tool opens its own **local screen or background window**, it releases it after the task. It also cleans up an implicitly opened sandbox on any incomplete run. To inspect a failure or continue a local session, call `desktop_open` first and pass its ID to `desktop_run_task`. A caller-opened desktop stays open across results until the caller closes it or the session ends.

### Run tasks while you work

`wait=False` starts the task and replies at once with its `task_id`, so the coding agent keeps working. With
`cloud=True`, each task gets its own E2B desktop:

```text
desktop_run_task(task="...", cloud=True, wait=False)   -> task_id
desktop_tasks()                                        -> each task's status
desktop_task(task_id)                                  -> running, or the result
desktop_task(task_id, wait=True)                       -> the result, when the task ends
desktop_task_stop(task_id)                             -> stops it
```

The reply that starts a task tells the coding agent to start a background agent that calls
`desktop_task(task_id, wait=True)`, so the result arrives in the chat when the task ends, without polling and
without being asked. A client with no background agents calls `desktop_task(task_id)` when it wants the result.

On a Mac, a task that ends also shows a notification: **Legato: Done** with the first sentence of the answer, or
**Legato: Not finished** with the reason. A task you stopped shows none, and neither does a `wait=True` run.
macOS lists it under Script Editor in System Settings > Notifications, where it can be turned off. The
answer's first sentence is on screen for anyone who can see it, and clicking the notification opens Script Editor.

With [Legato for Mac](mac.md) running and allowed to notify, a `cloud=True` task's notification comes from Legato
instead, and a click shows the result: the sentence, the screenshot and a link to the page. For that, the newest 50 such
results are saved on this Mac, each with its task, answer and screenshot ([where](mac.md#where-things-are)).

A server that works this Mac in the background and has a cloud to use (a key from `legato setup --cloud` and
`pip install "legatolabs[e2b]"`, or `--cloud SPEC`) tells the coding agent where a task belongs: a public website that
needs no sign-in can run with `cloud=True`; a site you are signed in to, a Mac app or localhost runs on this Mac. What
you ask for wins. The agent then starts cloud desktops by itself, and your E2B account pays for them. With no model
set up, or with `--allow-app`, it is told nothing about the cloud.

If a cloud task fails, Legato runs nothing on this computer in its place until you agree: the client shows a question
with the reason, and one yes lets one task run. A client that can't show it is told to ask you in the chat.

`desktop_screenshot` on a running task's `desktop_id` shows how it is going. A cloud task's desktop closes when
the task ends; `keep=True` keeps it after a successful run. At most 5 tasks run at once (`legato mcp --max-tasks N`).
The tasks live as long as the server: when it exits, they stop and their desktops close.

A cancelled visual wait stops polling when its in-flight read returns on server SDKs that handle MCP cancellation. Its screenshot is not recorded or returned as a completed wait.

## Tool reference

| tool | what it does |
|---|---|
| `desktop_open(width, height, url=None, app=None)` | opens a desktop (the configured local window, screen or sandbox); returns its id, size and first screenshot, and `{desktop_id, width, height, started, start_error}` as structured content. `width` and `height` size a new container or cloud desktop (default 1280x800); a real screen keeps its own size, which the result gives. With `url` or `app` it starts that first and returns once the window has drawn (`app` is an app name on macOS, a command on Linux and Windows); one that did not start is marked as a tool error (`isError`) with the reason in `start_error`, and the desktop is open all the same |
| `desktop_act(desktop_id, action, x, y, text, keys, direction, amount, end_x, end_y, observation="screenshot")` | Send input in pixels of the latest screenshot. The default reply includes the settled screen. Use `observation="immediate"` on a local screen to sample a moving scene directly after sending input. |
| `desktop_screenshot(desktop_id)` | the current screen |
| `desktop_read(desktop_id, max_chars=8000)` | the window's text without a screenshot, as an outline (`- heading "Counter"`, `- text "Count: 1"`, `- button "+1"`) of at most `max_chars` characters; in a browser, the page with its title and address. In the background on a Mac (the desktop's window, from its Accessibility tree) and on a Windows screen (the foreground window, from UI Automation). A custom desktop can implement `env.read(*, max_chars)` to return the text of its own target. Text waits use that reader too. An optional `env.wait_for_text_change(seconds)` can return early on a target-window notification and must return by the supplied timeout. Legato rereads the text after every wake |
| `desktop_wait(desktop_id, text=None, timeout_s=10, until="settled", region=None)` | waits for matching window text or a visual change. Text waits return matching lines or a tool error with the last text read. Visual waits return the whole screen and wait for the change to settle by default. Use `until="change"` to see the first detected change and `region` to watch just part of the screen. |
| `desktop_focus(desktop_id, window)` | brings a window to the front by its title or app name (part of either), instead of clicking the taskbar or dock; a tool error lists the open windows when none matches. On desktops that cannot focus a window it says so |
| `desktop_verify(desktop_id, expect, file=None)` | read-only: which of the exact strings in `expect` are in the window's text (what `desktop_read` reads) or, with `file`, in a file on the desktop's computer (text, `.docx`, `.xlsx`, `.pptx` or OpenDocument, read through its shell). A missing one is listed with the close miss found instead (`KSTR` where `KSTL` was expected) |
| `desktop_shell(desktop_id, command, timeout_s=30)` | runs a shell command on the desktop's computer (the container, the sandbox, or yours with `--local` or `--background`, where it is not sandboxed); returns its output and exit code |
| `desktop_run_task(task, desktop_id=None, model=None, provider=None, base_url=None, api_key_env=None, max_steps=40, timeout_s=None, max_requests=None, requirements=None, cloud=False, wait=True, keep=False)` | delegates a GUI task to the configured model or [one you name](#any-model-your-keys). Returns the report, final screen when available, and structured `status`, `answer`, `seconds`, `steps`, `error` and `cost_usd` (where reported). `requirements` (strings, or `{id, text, values}` with the exact strings each turns on) are kept by the agent, which with a planner or plan mode cannot finish while one is unverified; the reply then adds each one's `status` and `evidence`, `refused_done` and the `unverified` ids. An implicitly opened sandbox that completed the task also returns a [desktop ID for follow-up](#retrieve-a-sandbox-export). `cloud=True` runs the task in a fresh E2B desktop, whatever desktop the server was started with (the key comes from `legato setup --cloud`); `legato mcp --cloud SPEC` starts another sandbox instead: `docker`, `docker:IMAGE`, or your own, such as Daytona, as `path/to/file.py:function` ([sandboxes](sandboxes.md)); the reply adds `page`, the address of the web page it ended on, when its browser is Firefox and that page is in front; its desktop closes when the task ends, unless `keep=True` keeps it after a successful run and returns its `desktop_id`. `wait=False` replies at once with a `task_id` ([tasks that run while you work](#run-tasks-while-you-work)). Failed, timed-out or errored runs set `isError` in clients with structured results. `timeout_s` includes startup. Opening a desktop or taking a screenshot can finish after the deadline. |
| `desktop_task(task_id, wait=False)` | a `wait=False` task: `status` `running`, its seconds and `desktop_id` while it runs; when it has ended, the reply `desktop_run_task` gives. `wait=True` replies only when the task has ended |
| `desktop_tasks()` | every `wait=False` task on this server: `task_id`, `task`, `status`, `seconds`, `desktop_id`, `error` |
| `desktop_task_stop(task_id)` | stops a `wait=False` task before its next model call (`status` `cancelled`) and closes a desktop it opened |
| `desktop_close(desktop_id)` | stops the desktop (a container or sandbox is deleted; in the background, the browser window the desktop opened is closed, a new document stays open, and the app stays open). A normal server exit releases any desktops it still owns |

- **`desktop_act` lets your agent drive.** Use it when your agent's own model (for example Claude in Claude Code) does
  the computer use. Request `observation="text"` when you need to verify a field value or a message. The action
  still waits for the screen to settle. A successful read returns the window outline in the same reply, omitting the image.
  On Windows this action allows five seconds for its PowerShell read. If the reader is unavailable or returns
  no text, the reply includes the settled screenshot. Choose
  `observation="screenshot"` for canvases, drag targets and layout. Recordings retain the action's screenshot.
- **Screenshots are JPEG** (quality 85), the same pixels in about a fifth of the bytes, as the harness sends them.
  `legato mcp --image-format png` sends lossless PNG.
- **On your own Mac, with other apps open:** `legato mcp --local --wait-scope app` waits on the front app's windows
  only, so a chat or video animating elsewhere doesn't hold every action to the wait's cap.
- **In the background on your Mac:** `legato mcp --background` forces it whatever was saved. It takes no app name:
  the app is `desktop_open(app=...)`'s, else the one `legato setup --app` saved, else your default browser if it is
  Safari, Firefox or Chrome (the browsers background mode works in), else Safari.
- **Each background desktop gets a window of its own.** `desktop_open(app="Safari", url=...)` opens a new Safari
  window through its menu and address field (no Apple Events permission), so your tabs stay as they were and out of
  the agent's sight, and returns once the page has loaded and has the keyboard focus. TextEdit and other document apps
  get a new document; an app with neither is worked in its front window, which `desktop_open` names. Two desktops in
  one app each keep their own window.
- **`desktop_read` checks text without a screenshot.** Your agent can check that a page says `Count: 1` as it would
  with Playwright's snapshot. On a Mac in the background it reads the window that `desktop_act` works in; on Windows
  the foreground window: an Edge, Chrome or Firefox page, Notepad, a dialog, Settings. It uses the UI Automation that
  PowerShell ships with, so there is nothing to install.
- **Continuously moving scenes.** On a local screen, in a Mac VM guest, or with a directly attached input and screenshot
  provider, `desktop_act(desktop_id=id, action="click", x=x, y=y, observation="immediate")` returns one full
  capture after dispatch. The app may paint the effect in a later frame. Check with `desktop_screenshot` before
  repeating an input whose effect is unclear. The Python equivalent is `env.act(action, settle=False)`.
- **`desktop_verify` checks exact strings before you report done.** `desktop_verify(desktop_id=id, expect=["KSTL",
  "12.5%"])` says which are in the window and which are close misses, so a value retyped wrong is caught.
- **`desktop_wait` waits for what is on its way.** A window started with `desktop_shell` takes a moment to appear:
  `desktop_wait(text="Sign in")` returns when the window says so, and `desktop_wait()` when the screen has changed
  and holds still. A visual timeout returns the latest frame and says whether a change was seen.
  For example, if a progress indicator occupies a known rectangle in your last screenshot, use
  `desktop_wait(desktop_id=id, until="change", region=[240, 180, 600, 220])` to inspect its first visible update.
  The rectangle uses full-screenshot pixels and excludes the right and bottom edges. The reply shows the whole
  screenshot, which may still be moving. If the desktop resizes, inspect the new full screenshot to locate the indicator again.
- **A fixed-sleep baseline:** `legato mcp --fixed-wait 2` sleeps after every action instead of waiting for the screen.
- **See what the agent did:** `legato mcp --record DIR` saves every screenshot the agent got, with a `log.jsonl` of its
  actions, under `DIR/<desktop_id>/`, including each step of a `desktop_run_task`.
- **`desktop_shell` skips the screen** for what a command does faster: starting apps, reading files, checking results.
- **Limit delegated model calls.** Start the server with `legato mcp --max-requests-per-task N` to bound model HTTP attempts, including retries, per task. A caller can lower the ceiling with `max_requests`. Each invocation starts a new allowance. A server ceiling of zero advertises direct tools first. A request limit controls the number of attempts. The cost of each attempt depends on the model and tokens used.

## Any model, your keys

`desktop_run_task` runs the model `legato setup` saved, or the one your agent names. The model's name says where it
runs, each with that provider's own key:

| `model` | runs on | key |
|---|---|---|
| `claude-sonnet-5-5`, `claude-...` | Anthropic's API | `ANTHROPIC_API_KEY` |
| `gpt-...`, `o3`, `o4-mini` | OpenAI's API | `OPENAI_API_KEY` |
| `gemini-...` | Google's API | `GEMINI_API_KEY` |
| `grok-...` | xAI's API | `XAI_API_KEY` |
| `qwen/qwen3.8-27b`, `anthropic/claude-sonnet-5.5` (vendor/model) | OpenRouter | `OPENROUTER_API_KEY` |

`provider` names one instead (`together`, `fireworks`, `groq`, `cerebras` too), and `base_url` with `api_key_env`
any other OpenAI-compatible server. With [Claude Code](models.md#with-your-claude-code-login) as the saved model,
`claude-...` runs through it, on your own login. A server of your own saved with `legato setup` (a gateway, a
proxy) keeps every model name.

Give the server a key in either of two ways:

```bash
legato setup --add-key anthropic          # saved for this user; your default model stays as it is
claude mcp add legato -e ANTHROPIC_API_KEY=sk-ant-... -- legato mcp   # or in the client's env for the server
```

A key goes only to its own provider. With no key for the model it was asked for, the tool says which key is missing,
how to add it, and which providers it does have a key for. The Claude Desktop extension asks for OpenRouter, Anthropic
and OpenAI keys in its settings, all optional.

## Troubleshooting

If something fails, `legato doctor` (or `legato doctor --json`) says what is installed and set up, with the fix for
each. On a Mac it also takes one real window capture, as background mode does, and reports whether it works, stalled
(macOS's capture service is busy: Legato falls back to the slower `screencapture`) or failed. With a model on your
machine (`localhost`), it checks that the server answers.

On macOS, `desktop_open` warns when the host app lacks Accessibility permission. You can still
inspect the screen. Input returns an error until macOS grants access to the terminal, editor or
MCP client that started Legato. Follow the System Settings instructions in the tool response.

Some macOS virtual desktops return Safari’s toolbar with a blank page image even while its
Accessibility tree contains the loaded page. For a Mac background window, call
`desktop_read(desktop_id, include_points=true)` to get named controls and their center points
in window coordinates. Use a current point with `desktop_act`, then read again to check the result.
These points describe the control’s reported frame. A covered control or a layout change can
affect what a click reaches. Tasks that depend on colors, drawings or other pixel-only evidence
need a visibly rendered frame.

If macOS denies Screen Recording, the open reply includes that permission warning too.
A screenshot may then contain only wallpaper. Grant Screen Recording to the host app
before running a task that relies on the captured pixels.

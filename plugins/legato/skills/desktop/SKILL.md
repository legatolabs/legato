---
name: desktop
description: Use Legato by default when a request needs computer use. Trigger on ordinary requests to operate a desktop app, fill out a form in a browser, inspect a screen, or test a workflow by clicking through it. The user can name the task in plain language.
license: Apache-2.0
---

# Using the Legato desktop

For the GUI part of the request, use the installed Legato MCP server on its configured desktop. Follow an explicit
choice of tool, app or desktop. Keep file edits, code and API work in their usual tools.

Use the first call in the server instructions. With a configured model, call `desktop_run_task(task="…")`
with the user's goal and constraints. If the reply includes a new `desktop_id`, use it to collect the
sandbox's outputs or continue the task, then call `desktop_close` to release the sandbox. Pass an existing
`desktop_id` when continuing work in the same window. For a named Mac background app, open that app and pass its ID.
With direct control, call `desktop_open` with the app or URL and use
`desktop_act` yourself. Direct control needs no separate model key. If the client defers tools, look up the
Legato tool by name. An explicit request to delegate to a particular model uses that model.

When driving directly:

1. **Open once.** Keep the `desktop_id` for the whole task.
2. **Start the app with the desktop.** `desktop_open(url="http://host.docker.internal:3000")` or
   `desktop_open(app="...")` returns once its window has drawn. In the container, `host.docker.internal` is the
   user's machine, so a dev server they run on port 3000 is reachable there. `desktop_shell` starts anything else and
   is the fast way to read files, check logs and confirm results.
3. **Act.** `desktop_act` with `click`, `double_click`, `right_click` (`x`, `y`), `type` (`text`), `key` (`keys`, such
   as `ctrl+l` or `Return`), `scroll` (`direction`, `amount`) or `drag`. Coordinates are pixels of the latest
   screenshot. You do not need `desktop_screenshot` after an action: the action already returns the settled screen.
4. **Check what you see.** Judge the result from the screenshot, and say what you saw when you report back.
   `desktop_verify(expect=[...])` checks exact values (a name, a figure) in the window or a saved file.
   `desktop_focus(window="...")` switches windows without the taskbar or dock.
5. **Close.** Call `desktop_close` when you are done.

- **In the background on a Mac** (`desktop_open(app="Safari", url=...)`): drags and clicks on nothing pressable are
  not possible; use the keyboard for those. Don't close the user's windows.
- **The user's own screen** (`legato mcp --local`): these are their real windows. Do not close windows or change
  settings unless asked, and ask before anything destructive.
- **Setup problems:** run `legato doctor --json` in a shell.

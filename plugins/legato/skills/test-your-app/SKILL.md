---
name: test-your-app
description: After you change an app with a user interface, open it with Legato and check the change works the way a user would see it, before you say you are done. Trigger after editing a desktop app (Electron, Tauri, a native macOS or Windows app, Qt, GTK, Tk, a Python or Java GUI, a game's menus) or a web app's front end, and whenever the user asks to test, QA, smoke-test, click through or "check it actually works".
license: Apache-2.0
---

# Test your app with Legato

Tests that pass are not the same as an app that works. After a change to anything a person sees, run the app on a
desktop, use it the way a person would, and report what you saw. Use the Legato MCP server's tools; the `desktop`
skill has the details of each one.

## 1. Plan 2 to 5 checks (before opening anything)

From your diff and the user's request, write down:
- **The changed path:** the feature or fix itself, with the exact thing that proves it ("the counter shows 3 after
  three clicks", "Save writes report.pdf").
- **The main path next to it:** the flow a user would take through the changed screen, so you catch what you broke.
- **One edge:** empty input, a long name, a second window, a small screen, whatever your change makes risky.

Say the plan to the user in one or two lines. Keep it short: a smoke test, not a test suite.

## 2. Run the build you just changed

- **Build first.** Rebuild after every fix. An app started from an old build tests nothing.
- **Start it with the desktop:** `desktop_open(app="<command that starts it>")` on Linux and Windows, an app name on
  macOS, or `desktop_open(url="http://localhost:3000")` for a web front end (in the Docker desktop, the user's
  machine is `host.docker.internal`). For anything else, `desktop_shell` with `nohup <command> >/dev/null 2>&1 &`
  (PowerShell: `Start-Process`), then `desktop_wait()` for its window.
- **Same machine.** A desktop app must run where the desktop is. On the user's own screen it is their project
  folder; in a sandbox, copy or build the app there with `desktop_shell` first.
- **Use test data.** Point the app at a throwaway profile, folder or database when it has one. Do not change the
  user's real documents or settings to test.

## 3. Drive it like a user

- Act with `desktop_act`; each action returns the settled screen. Use the keyboard when a click target is small or
  moves.
- Check values with text, not by eyeballing pixels: `desktop_read` for what the window says, `desktop_verify(expect=[...])`
  for the exact strings each check needs, `desktop_wait(text=...)` for something that loads.
- When a check fails, read the app's output or log with `desktop_shell` before changing code. Fix, rebuild, rerun the
  failed check, then run the whole plan once more.
- With a model configured, a long flow can go to `desktop_run_task(task="...")` as one call; still verify the
  result yourself with `desktop_verify`.

## 4. Report what you saw

One line per check, with the evidence:

```
✓ changed path: three clicks on "+", the counter shows "Count: 3" (desktop_verify)
✗ main path: Save does nothing; the log says PermissionError on ~/Reports (fixed: create the folder; rerun ✓)
✓ edge: a 200-character name wraps inside the card
```

Then say what you could not check (a platform you did not run, a flow behind a sign-in) instead of implying it
passed. Never report a pass you did not see on the screen or in `desktop_verify`.

## 5. Clean up

`desktop_close` the desktop and stop anything you started, unless the user wants the app left open. On the user's own
screen, leave their other windows as they were.

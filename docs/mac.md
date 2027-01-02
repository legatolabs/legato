# Legato for Mac

Hold Fn, say what to do, and watch Legato do it in the apps you already use, with the model you choose.

[Download Legato for Mac](https://github.com/legatolabs/legato/releases/latest/download/Legato.dmg) · Apple silicon,
macOS 14 or later · signed and notarized, and it updates itself.

## First launch

1. Drag Legato into Applications and open it. It lives in the menu bar.
2. Allow what it asks for: **Accessibility** (to click and type), **Screen Recording** (to see the screen) and
   **Input Monitoring** (for the Fn key and for noticing when you take over). System Settings opens on each list that
   still needs it, with a card next to it: drag the Legato icon from the card into the list.
3. If you used `legato setup`, the app starts with that model. You can choose another in Settings: OpenAI, Claude,
   Gemini, Grok, OpenRouter, Together, Fireworks, Groq, Cerebras, or any OpenAI-compatible server, including one on your
   own Mac. The key is kept in your Keychain. With [Claude Code](https://claude.com/claude-code) installed you can use
   your own Claude plan instead of a key: choose **Use my Claude plan** and sign in
   ([what that means](models.md#with-your-claude-code-login)).

## Using it

- **Ask:** hold Fn and say the task, or tap Fn (or ⌥⇧Space) and type it. Legato starts where you are: the app in
  front, its window and selected text go to the model with the task. Legato omits selections from fields
  macOS identifies as secure.
- **Watch:** a pill at the bottom of the screen says what it is doing, and a cursor glides to each target and names
  it ("Click · Send").
- **Take over.** Move the mouse, click or press a key to pause. Choose **Resume** when you are ready.
  Press Esc or choose **Stop** to end the run. An action already sent to the app can take effect and appears in History.
- **Sign in yourself.** The model can use your existing session or choose the account you specified. When the
  next step needs private input, your approval or verification, it can hand you the current window. Complete
  that step in the app and choose **Resume**. The run takes no screenshots and makes no model calls while the
  handoff waits. Resume gives the model a fresh view. Choose **Stop** to end the task from the handoff.
- **Risky actions wait for your yes:** clicking Send, Delete, Pay or Sign out, quitting apps, deleting files, and
  shell commands that delete, send or change settings.
- **Switch models** from the command bar (⌘1 to ⌘4, ⌘K for all).
- **Cost cap:** a task stops at $1 by default (Settings), counted from the cost the provider reports.
- **Results of cloud tasks your coding agent hands off** ([how](mcp.md#run-tasks-while-you-work)): a notification says
  how each ended. Click it for the screenshot, a link to the page and, under **More**, the whole answer or what to do
  about an error. It opens over the app you are in, fullscreen too. Legato has to be running. macOS asks once whether
  Legato may notify you; Settings shows what you chose.
- **History:** every run is kept, with a screenshot per step, the actions, the time and the cost.

It uses the same agent as `legato run` on a Mac's screen: one plan per turn, with a shell and AppleScript beside the
screen where they are faster than clicking. A model selected in the app applies to the app. The terminal, Python and
your coding agents use the configuration from `legato setup`.

## Where things are

- Runs: `~/Library/Application Support/Legato/runs/`
- Results of handed-off tasks, the newest 50, with their screenshots: `~/Library/Application Support/Legato/handoffs/`
- Log: `~/Library/Logs/Legato/engine.log`
- Source: [`app/macos`](https://github.com/legatolabs/legato/tree/main/app/macos) (Swift) and
  [`legato/app_engine/`](https://github.com/legatolabs/legato/tree/main/legato/app_engine) (the engine)

## Not yet

- The main display only.
- Background mode (working in one app while you use the Mac) is in the terminal, Python and MCP, not yet in the app.

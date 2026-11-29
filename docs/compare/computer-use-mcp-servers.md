# Computer-use MCP servers for coding agents, compared

These give Claude Code, Codex, Cursor or another MCP client a desktop to see and operate. They differ most in where
the desktop runs and how they see the screen. Checked against each project's own docs on 13 November 2026.

| project | the desktop | sees the screen through | after an action | own model loop | license |
|---|---|---|---|---|---|
| [Legato](https://github.com/legatolabs/legato) | a Mac background window, your own screen, a Docker container, a Linux sandbox, or E2B | screenshots and pixel coordinates, plus accessible text on supported desktops | returns a settled screenshot or, on request, the window's text when available | whole-task delegation to the configured vision model | Apache-2.0 |
| [Claude Code computer use](https://code.claude.com/docs/en/computer-use) | your own screen (CLI: macOS) | screenshots | not stated | no | proprietary; Pro, Max or Ultra plan |
| [Cua Driver](https://github.com/trycua/cua) | your own computer, in the background (macOS, Windows, Linux) | accessibility tree and screenshots | waits up to 300 ms for a new window, menu or dialog | no | MIT |
| [Hybrid Computer Use (Microsoft Research)](https://github.com/microsoft/Hybrid-Computer-Use) | an already-running desktop (Linux, macOS, Windows), one desktop per server process | accessibility tree (AT-SPI2, AX, UI Automation) and screenshots | `AX` runs up to 64 actions with waits and returns a diff of the tree | no | MIT |
| [Cua `cua mcp`](https://github.com/trycua/cua) | local containers and VMs, or your own cloud account | not stated | not stated | no | MIT |
| [Open Computer Use (iFurySt)](https://github.com/iFurySt/open-computer-use) | your own computer (macOS; Windows and Linux experimental) | accessibility tree and screenshots | Linux: a fixed 120 ms, then a snapshot | no | MIT |
| [Open Computer Use (Yambr)](https://github.com/Yambr/open-computer-use) | self-hosted Docker workspaces, one per chat, with Docker Compose | a browser through Playwright, a terminal | not stated | coding sub-agents (Claude Code, Codex or OpenCode) | FSL-1.1-Apache-2.0; its README calls it a proof of concept |
| [computer-use-mcp](https://github.com/domdomegg/computer-use-mcp) | your own computer | screenshots and coordinates | returns `ok`; the model takes a new screenshot | no | MIT |
| [munim-computer-use](https://github.com/munimtechnologies/munim-computer-use) | your own computer, in the background (macOS, Windows, Linux) | accessibility tree, OCR fallback | optional: until accessibility notifications stop | no | Apache-2.0 |
| [Windows-MCP](https://github.com/CursorTouch/Windows-MCP) | your Windows PC, or another one over HTTP | Windows UI Automation tree, optional screenshot | no automatic wait; `Wait` and `WaitFor` tools | no | MIT |
| [Peekaboo](https://github.com/openclaw/Peekaboo) | your own Mac, in the background | accessibility tree and screenshots | no automatic wait; `wait_for` on click | yes: `peekaboo agent` | MIT |
| [MacOS-MCP](https://github.com/CursorTouch/MacOS-MCP) | your Mac, or another one over HTTP | accessibility tree, then coordinates | no automatic wait; `Wait` tool | no | MIT |
| [Terminator](https://github.com/mediar-ai/terminator) | your Windows PC or a headless Windows VM | accessibility tree | no automatic wait; `wait_for_element` tool | no | MIT |

## Which to use

- **Keep the agent off your own screen, with nothing to set up but Docker:** Legato (`legato mcp --sandbox docker`).
  For VMs or your own cloud account, also look at Cua's `cua mcp`.
- **Test the app you are building:** Legato's container reaches your dev server at `host.docker.internal`
  ([guide](../guides/coding-agent-computer.md)).
- **Keep using your Mac.** Legato's background mode works in a [single app window](../sandboxes.md#in-the-background-while-you-keep-working-macos) while your pointer stays free. Cua Driver, munim, Open Computer Use and Peekaboo also offer background control. On Windows, Legato's local desktop uses your real mouse.
- **Accessibility-tree control on Linux as well as macOS and Windows:** Hybrid Computer Use.
- **Native Windows automation:** Windows-MCP or Terminator.
- **Hand a long GUI task to a cheaper model,** or measure agents: Legato (`desktop_run_task`,
  [benchmarks](../benchmarks.md)). RL rollouts at scale are part of Legato Cloud, in beta ([rl.md](../rl.md)).
- **No install, on a Claude plan, on a Mac:** Claude Code's built-in computer use. On Linux, a Team plan, Bedrock, in
  `claude -p` or in parallel sessions, it isn't available; Legato is ([guide](../guides/claude-code-computer-use-anywhere.md)).

Legato uses pixel coordinates for clicks and drags. A Mac background window or Windows foreground window also exposes accessible text through `desktop_read`. A custom desktop can supply a reader. [MCP tool reference](../mcp.md#tool-reference).

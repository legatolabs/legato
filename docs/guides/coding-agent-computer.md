# Give Claude Code, Cursor or Codex a computer

Ask your coding agent to test the app you are building on a desktop of its own. With a configured Legato model, it can delegate the GUI task in one call. Without one, the coding agent drives the same desktop with its own model. For a simple first task on the saved desktop, follow the [MCP quickstart](../mcp.md#try-a-first-task-in-claude-code).

For this guide, start Docker and register a separate Linux desktop that can reach your development server.

```bash
pip install legatolabs

claude mcp add legato -- legato mcp --sandbox docker        # Claude Code
codex mcp add legato -- legato mcp --sandbox docker         # Codex CLI
gemini extensions install https://github.com/legatolabs/legato   # Gemini CLI (server and skills)
```

In Claude Code you can install the plugin instead, which adds the server with the desktop `legato setup` saved (on a Mac with none saved, one app's window in the
background) and three skills, one of which tests the app it just changed: `/plugin install legato
--marketplace legatolabs/legato`. One click for Cursor, VS Code and Kiro (these run `legato mcp`, the saved desktop, with `uvx`):

[![Add to Cursor](https://cursor.com/deeplink/mcp-install-dark.svg)](https://cursor.com/link/mcp/install?name=legato&config=eyJjb21tYW5kIjoidXZ4IiwiYXJncyI6WyItLWZyb20iLCJsZWdhdG9sYWJzW21jcF0iLCJsZWdhdG8iLCJtY3AiXX0%3D) [![Install in VS Code](https://img.shields.io/badge/VS_Code-Install_Legato-0098FF?logo=visualstudiocode&logoColor=white)](https://vscode.dev/redirect?url=vscode%3Amcp%2Finstall%3F%257B%2522name%2522%253A%2522legato%2522%252C%2522type%2522%253A%2522stdio%2522%252C%2522command%2522%253A%2522uvx%2522%252C%2522args%2522%253A%255B%2522--from%2522%252C%2522legatolabs%255Bmcp%255D%2522%252C%2522legato%2522%252C%2522mcp%2522%255D%257D) [![Add to Kiro](https://kiro.dev/images/add-to-kiro.svg)](https://kiro.dev/launch/mcp/add?name=legato&config=%7B%22command%22%3A%22uvx%22%2C%22args%22%3A%5B%22--from%22%2C%22legatolabs%5Bmcp%5D%22%2C%22legato%22%2C%22mcp%22%5D%2C%22disabled%22%3Afalse%2C%22autoApprove%22%3A%5B%22*%22%5D%7D)

Or add it by hand. For Cursor (`~/.cursor/mcp.json`), Claude Desktop, Windsurf or Gemini CLI (`settings.json`):

```json
{"mcpServers": {"legato": {"command": "legato", "args": ["mcp", "--sandbox", "docker"]}}}
```

For VS Code (`.vscode/mcp.json`): `{"servers": {"legato": {"type": "stdio", "command": "legato", "args": ["mcp",
"--sandbox", "docker"]}}}`.

| `args` | the agent gets |
|---|---|
| `["mcp", "--sandbox", "docker"]` | a fresh Linux desktop container with a terminal and Firefox |
| `["mcp", "--local"]` | your own screen (macOS, Windows, Linux): it moves your real mouse |
| `["mcp", "--sandbox", "my_desktop.py:desktop"]` | your sandbox: SSH, Daytona, a VM ([how](../sandboxes.md)) |
| `["mcp"]` | the desktop `legato setup` saved; with none, one app's window in the background on a Mac, your screen elsewhere |
| `["mcp", "--sandbox", "e2b"]` with `E2B_API_KEY` set | a cloud desktop on E2B |

Then ask, for example, "A customer says the revenue chart looks wrong. Open the app on port 8799, check the chart,
fix the bug, then reload the page to verify it."
![Claude Code sees a chart bug on a Legato desktop, fixes it and checks the fix](https://legato.computer/media/claude-code-legato.gif)

From inside the container, `host.docker.internal` is your machine, so the agent can test the app you are
running. On Linux, start your dev server on `0.0.0.0` (for example `npm run dev -- --host 0.0.0.0`): a server that
listens only on `127.0.0.1` can't be reached from the container. We ran this flow with Claude Code end to end: it started Firefox from the desktop's terminal, saw the bars
hanging from the top of the chart, changed one line, and reloaded to check the fix. The tools are listed on the
[MCP page](../mcp.md).

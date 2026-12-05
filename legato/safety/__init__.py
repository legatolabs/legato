"""Safety for `legato.local()`, where the agent has the person's real mouse, keyboard, files and accounts.

- `permissions()`: whether macOS lets this process post input (Accessibility) and capture the screen (Screen
  Recording), and what to change in System Settings when it does not. It only reads: nothing is requested or shown.
- `Stopped`: the person stopped the agent (the mouse in a corner of the screen, or Escape held down).
- `risky(...)` and `Denied`: the short list of actions that need the person's yes before they run.
- `command_risk(cmd)`: why a command for this computer's shell waits for a yes (the Mac app's shell and AppleScript
  tools, `legato.tools.shell_tool` and `applescript_tool`, use it); `shell_risk(cmd)` adds the typed-command rules
  for PowerShell and is what the MCP server's shell and the "planner" preset's shell check.

The list covers what can be read from the action itself: key combinations and typed shell commands. A click is a
pair of coordinates, so a click on a Delete, Send or Buy button is not caught, nor is a menu item, a drag to the
Trash, or a command hidden behind an alias or a script. Use a spare account or a VM for anything those could hurt.

rules.py says what needs a yes, confirm.py asks for it, access.py reads the macOS permissions and the Escape key.
"""
from legato.safety.access import PANE, TERMINALS, escape_held, host_app, permission_problems, permissions
from legato.safety.confirm import (ASK_TIMEOUT_S, Confirm, Denied, NeedsYes, Stopped, Unavailable, ask,
                                   at_terminal, default_confirm, deny, deny_and_say)
from legato.safety.rules import (ENTER, command_needs_ok, command_risk, is_delete, is_enter, is_select_all, keys_risk,
                                 new_file, shell_risk, text_risk)

__all__ = ["ASK_TIMEOUT_S", "Confirm", "Denied", "ENTER", "NeedsYes", "PANE", "Stopped", "TERMINALS", "Unavailable",
           "ask", "at_terminal", "command_needs_ok", "command_risk", "default_confirm", "deny", "deny_and_say",
           "escape_held", "host_app", "is_delete", "is_enter", "is_select_all", "keys_risk", "new_file",
           "permission_problems", "permissions", "shell_risk", "text_risk"]

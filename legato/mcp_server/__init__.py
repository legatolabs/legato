"""Legato as an MCP server: give any agent (Claude Code, Codex, Cursor, your own) a computer, with Legato's wait
for the screen after every action.

    legato setup                                   # adds it to the coding agents it finds, with your desktop
    claude mcp add legato -- legato mcp            # by hand: the desktop legato setup saved (on a Mac, default:
                                                   # one app's window in the background, so you keep the Mac)
    claude mcp add legato -- legato mcp --sandbox docker   # a desktop container (needs Docker)
    claude mcp add legato -- legato mcp --local            # this computer's whole screen
    claude mcp add legato -- legato mcp --sandbox my_desktop.py:desktop   # your own sandbox (docs/sandboxes.md)

Tools:
- desktop_open: open a desktop and return its first screenshot. With url or app, it starts that first and returns
  once its window has drawn.
- desktop_act: click, type, press keys, scroll or drag. The tool returns once the screen has stopped changing, with
  the new screenshot. Coordinates are pixels of the last screenshot.
- desktop_screenshot: the current screen.
- desktop_read: the window's text as an outline, to check what it says without a screenshot: in the background on
  a Mac (its Accessibility tree) and on a Windows screen (the foreground window, UI Automation).
- desktop_wait: wait until given text is in the window, or until the screen has changed and holds still.
- desktop_focus: bring a window to the front by its title or app name, instead of clicking the taskbar or dock.
- desktop_verify: which exact strings the window's text (or a file) has, and the close misses (KSTR for KSTL).
- desktop_shell: run a shell command on the desktop's computer and get its output and exit code.
- desktop_run_task: hand a whole task to Legato's own agent (your saved model, or one you name) and get back its
  report and the final screen; with requirements, each one's status and evidence.
- desktop_close: stop the desktop.

server.py builds the server; the tools come in groups that share the open desktops through one `Desktops` object
(state.py): open_close.py, screen.py, shell.py and run_task.py. cli.py is `legato mcp`; base.py what they all use.
"""
from legato.mcp_server.base import to_image
from legato.mcp_server.cli import add_screen_options, connect, main, ssh_command
from legato.mcp_server.open_close import launch_command, wait_for_launch
from legato.mcp_server.run_task import no_key, seed_requirements
from legato.mcp_server.server import build_server, e2b_factory
from legato.mcp_server.state import Desktops, ask_first, file_text, windows_screen

__all__ = ["Desktops", "add_screen_options", "ask_first", "build_server", "connect", "e2b_factory", "file_text",
           "launch_command", "main", "no_key", "seed_requirements", "ssh_command", "to_image", "wait_for_launch",
           "windows_screen"]

"""desktop_shell: a command on the desktop's computer (not with --allow-app)."""
from __future__ import annotations

import time
from typing import Any

from legato.mcp_server.base import ToolError, _said
from legato.mcp_server.state import Desktops, ask_first
from legato.tools import bash


def register(srv: Any, st: Desktops) -> None:
    """desktop_shell, unless the server is limited to allowed apps."""
    keep, get, allowed_apps = st.keep, st.get, st.allowed_apps

    @_said
    def desktop_shell(desktop_id: str, command: str, timeout_s: float = 30.0) -> str:
        """Run a shell command on the desktop's computer and return its output (stdout and stderr) and exit code.
        Use it to start apps, read and write files and check results; it is faster than the screen. On Windows the
        shell is PowerShell; elsewhere bash. Start a GUI app in the background, or the command waits for it to exit:
        `nohup app >/dev/null 2>&1 &` (macOS, Linux), `Start-Process app` (Windows). Its window takes a moment to
        appear: call desktop_wait before looking (desktop_open's url and app wait by themselves). timeout_s: 1 to
        300."""
        d = get(desktop_id)
        try:
            tool = bash(d["env"], timeout_s=min(max(float(timeout_s), 1.0), 300.0))
        except TypeError:
            raise ToolError("this desktop has no shell") from None
        ask_first(d["env"], command)
        t = time.monotonic()
        out = tool.handler({"command": command})
        keep(desktop_id, "shell", None, command=command, seconds=round(time.monotonic() - t, 3))
        return out

    if allowed_apps is None:
        srv.tool()(desktop_shell)

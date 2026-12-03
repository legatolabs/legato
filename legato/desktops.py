"""The built-in desktops, by the name each has everywhere (`--desktop`, `desktop=`: legato.config.WHERE), and what
each can do. docs/sandboxes.md shows this table, and a test keeps the two the same.

    python -m legato.desktops        # the table, as Markdown
"""
from __future__ import annotations

from legato.env import LINUX_SANDBOX, Capabilities


def builtin() -> dict[str, Capabilities]:
    """What each built-in desktop declares, by name. `screen` is listed once for each system it runs on."""
    from legato.background import BACKGROUND
    from legato.local import screen_capabilities
    from legato.vm import GUEST
    return {"screen (macOS)": screen_capabilities("darwin"), "screen (Windows)": screen_capabilities("win32"),
            "screen (Linux)": screen_capabilities("linux"), "app:NAME": BACKGROUND, "vm": GUEST,
            "docker": LINUX_SANDBOX, "e2b": LINUX_SANDBOX}


HEAD = ("`--desktop`", "System", "Shell", "AppleScript", "Apps", "Drag", "Copy and paste", "Save, export, print",
        "Your pointer and keyboard")
SYSTEMS = {"macos": "macOS", "windows": "Windows", "linux": "Linux", "unknown": "?"}
SHELLS = {"bash": "bash", "powershell": "PowerShell", "": "no"}


def row(name: str, c: Capabilities) -> tuple[str, ...]:
    yes = lambda ok: "yes" if ok else "no"  # noqa: E731
    return (f"`{name.split(' ')[0]}`", SYSTEMS[c.os], SHELLS[c.shell], yes(c.applescript),
            "all" if c.apps == "all" else "one", yes(c.drag), yes(c.clipboard), yes(c.save),
            "stay yours" if c.own_input else "the agent uses them")


def markdown() -> str:
    lines = ["| " + " | ".join(HEAD) + " |", "|" + "---|" * len(HEAD)]
    lines += ["| " + " | ".join(row(name, caps)) + " |" for name, caps in builtin().items()]
    return "\n".join(lines)


if __name__ == "__main__":
    print(markdown())

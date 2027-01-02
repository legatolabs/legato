"""Every test gets its own empty Legato config and no model keys, so the machine's own `legato setup` choice and
keys never leak in.

Tests live in one folder per area (tests/README.md) and import each other's fakes by module name (`from test_harness
import server`), and the hand-run scripts in tests/manual by theirs, so every test folder is on sys.path."""
from pathlib import Path
import sys
import threading

import pytest

_HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(d) for d in sorted({p.parent for p in _HERE.rglob("*.py")} - {_HERE})
                if "__pycache__" not in d.parts and str(d) not in sys.path]


@pytest.fixture(autouse=True)
def own_config(tmp_path, monkeypatch):
    monkeypatch.setenv("LEGATO_CONFIG", str(tmp_path / "legato-config.json"))
    from legato.config import PROVIDERS
    for name in ("LEGATO_MODEL", "LEGATO_BASE_URL", "LEGATO_API_KEY", "LEGATO_DESKTOP", "LEGATO_APP", "E2B_API_KEY",
                 *(p.key_env for p in PROVIDERS.values() if p.key_env)):
        monkeypatch.delenv(name, raising=False)
    return tmp_path / "legato-config.json"


@pytest.fixture(autouse=True)
def own_coding_agent_settings(tmp_path, monkeypatch):
    """`legato setup --mcp` writes Claude Code's and Codex's settings: tests keep theirs private."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))


@pytest.fixture(autouse=True)
def no_shared_stall_note(tmp_path, monkeypatch):
    """Background mode notes a window-capture stall in ~/.cache for the next process: tests keep theirs private."""
    try:
        import legato.desktops.background as bg
    except ImportError:
        return
    monkeypatch.setattr(bg.stall, "_stall_file", lambda: tmp_path / "capture-stalled")
    monkeypatch.setattr(bg.stall, "_windows_dir", lambda: tmp_path / "windows")       # and its windows, for other processes


@pytest.fixture(autouse=True)
def a_text_reader(monkeypatch):
    """Plans offer click_text, wait_for and labelled clicks only where a text reader is installed (plan.can_read:
    macOS Vision or rapidocr). Tests fake the reader (plan.read_lines), so they get that plan everywhere, Linux CI
    included; a test about a computer with no reader sets can_read to False itself."""
    try:
        from legato.loop import plan as plans
    except ImportError:
        return
    monkeypatch.setattr(plans, "can_read", lambda: True)


@pytest.fixture(autouse=True)
def no_banners(tmp_path, monkeypatch):
    """A task the MCP server ran in the background ends with a macOS notification: tests show none, and each waits for
    its own tasks, so that no late one reaches the next test. Gives the real function, for the test of it."""
    try:
        import legato.mcp_server.handoffs as handoffs
        import legato.mcp_server.tasks as tasks
    except ImportError:
        yield None
        return
    real = getattr(tasks, "banner", None)
    monkeypatch.setattr(handoffs, "FOLDER", tmp_path / "handoffs")                # nor write where the app looks
    monkeypatch.setattr(handoffs, "WAIT_S", 0.0)
    monkeypatch.setattr(tasks, "banner", lambda title, text: None, raising=False)
    yield real
    while left := [t for t in threading.enumerate() if t.name.startswith("legato-task-")]:      # one can start another
        left[0].join(5)
        assert not left[0].is_alive(), f"{left[0].name} outlived its test"

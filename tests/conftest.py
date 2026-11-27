"""Every test gets its own empty Legato config and no model keys, so the machine's own `legato setup` choice and
keys never leak in."""
import pytest


@pytest.fixture(autouse=True)
def own_config(tmp_path, monkeypatch):
    monkeypatch.setenv("LEGATO_CONFIG", str(tmp_path / "legato-config.json"))
    from legato.config import PROVIDERS
    for name in ("LEGATO_MODEL", "LEGATO_BASE_URL", "LEGATO_API_KEY", "LEGATO_DESKTOP", "LEGATO_APP",
                 *(p.key_env for p in PROVIDERS.values() if p.key_env)):
        monkeypatch.delenv(name, raising=False)
    return tmp_path / "legato-config.json"


@pytest.fixture(autouse=True)
def no_shared_stall_note(tmp_path, monkeypatch):
    """Background mode notes a window-capture stall in ~/.cache for the next process: tests keep theirs private."""
    try:
        import legato.background as bg
    except ImportError:
        return
    monkeypatch.setattr(bg, "_stall_file", lambda: tmp_path / "capture-stalled")
    monkeypatch.setattr(bg, "_windows_dir", lambda: tmp_path / "windows")       # and its windows, for other processes


@pytest.fixture(autouse=True)
def a_text_reader(monkeypatch):
    """Plans offer click_text, wait_for and labelled clicks only where a text reader is installed (plan.can_read:
    macOS Vision or rapidocr). Tests fake the reader (plan.read_lines), so they get that plan everywhere, Linux CI
    included; a test about a computer with no reader sets can_read to False itself."""
    try:
        from legato import plan as plans
    except ImportError:
        return
    monkeypatch.setattr(plans, "can_read", lambda: True)


@pytest.fixture(autouse=True)
def no_real_displays(monkeypatch):
    """Connecting a virtual display changes the screen layout of the Mac the tests run on, and the display helper
    would keep it connected afterwards. A test that reaches either without faking it fails here instead. The live
    test (LEGATO_TEST_BACKGROUND=1) is the one that makes real ones."""
    import os
    import sys
    if os.environ.get("LEGATO_TEST_BACKGROUND"):
        return
    try:
        from legato import display_helper as dh
    except ImportError:
        return

    def refuse(width, height):
        raise AssertionError("a test must not connect a real display")
    monkeypatch.setattr(dh, "_Display", refuse)
    monkeypatch.setattr(dh, "_COMMAND", [sys.executable, "-c", "raise SystemExit('tests do not start the display helper')"])

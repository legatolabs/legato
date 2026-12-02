"""site/install.sh and install.ps1: the one command on legato.computer that installs Legato and adds it to the coding
agents found. Its whole run (uv, PyPI, the agents) is checked by hand on a fresh home; here, what can break quietly."""
import shutil
import subprocess
from pathlib import Path

import pytest

SITE = Path(__file__).resolve().parent.parent / "site"


def test_install_sh_parses_and_does_the_three_steps():
    sh = SITE / "install.sh"
    if shutil.which("sh"):
        assert subprocess.run(["sh", "-n", str(sh)]).returncode == 0
    text = sh.read_text()
    assert "astral.sh/uv/install.sh" in text and "tool install --quiet --upgrade legatolabs" in text
    assert 'setup --mcp "$MCP"' in text and "LEGATO_MCP:-all" in text


def test_install_ps1_does_the_same():
    text = (SITE / "install.ps1").read_text()
    assert "astral.sh/uv/install.ps1" in text and "tool install --quiet --upgrade legatolabs" in text
    assert "setup --mcp $mcp" in text and "LEGATO_MCP" in text


def test_the_site_serves_both():
    build = (SITE / "build.mjs").read_text()
    assert '"install.sh", "install.ps1"' in build


@pytest.mark.skipif(not shutil.which("sh"), reason="needs a POSIX shell")
def test_without_a_coding_agent_it_says_how_to_go_on(tmp_path):
    """LEGATO_MCP=none: installed, nothing registered, and the next step printed (legato is faked: no network)."""
    home = tmp_path / "home"
    (home / ".local" / "bin").mkdir(parents=True)
    fake_uv = home / ".local" / "bin" / "uv"
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "legato").write_text("#!/bin/sh\necho 'legato 9.9.9'\n")
    (tools / "legato").chmod(0o755)
    fake_uv.write_text(f"#!/bin/sh\n[ \"$1 $2\" = 'tool dir' ] && echo {tools}\nexit 0\n")
    fake_uv.chmod(0o755)
    out = subprocess.run(["sh", str(SITE / "install.sh")], capture_output=True, text=True,
                         env={"HOME": str(home), "PATH": "/usr/bin:/bin", "LEGATO_MCP": "none"})
    assert out.returncode == 0, out.stderr
    assert "legato 9.9.9" in out.stdout and "run: legato setup" in out.stdout

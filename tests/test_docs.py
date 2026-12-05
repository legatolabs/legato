from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.parametrize("doc", ["docs/setup.md", "docs/mcp.md", "llms.txt"])
def test_the_setup_check_asks_for_something_example_com_still_shows(doc):
    """example.com dropped its heading; a coding agent following the setup check looked for one and found nothing.
    The check asks for the page's title, which is still Example Domain."""
    text = (ROOT / doc).read_text(encoding="utf-8")
    assert "main heading" not in text
    assert "example.com" in text and "page's title" in text and "Example Domain" in text


@pytest.mark.parametrize("doc", ["docs/mcp.md", "docs/guides/coding-agent-computer.md"])
def test_the_kiro_link_adds_legato_without_asking_before_each_tool(doc):
    """Kiro asks before every tool not in `autoApprove`; `"*"` approves all of Legato's, as setup does for Claude
    Code and Codex. Each link runs the same server as the other one-click links."""
    import json
    import re
    from urllib.parse import parse_qs, urlparse

    links = re.findall(r"https://kiro\.dev/launch/mcp/add\?[^)\s]+", (ROOT / doc).read_text(encoding="utf-8"))
    assert links
    for link in links:
        q = parse_qs(urlparse(link).query)
        config = json.loads(q["config"][0])
        assert q["name"] == ["legato"] and config["autoApprove"] == ["*"]
        assert config["args"] == ["--from", "legatolabs[mcp]", "legato", "mcp"]

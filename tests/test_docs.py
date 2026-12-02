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

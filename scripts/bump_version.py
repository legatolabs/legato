"""Set the release version everywhere it is written: python scripts/bump_version.py 0.4.0

pyproject.toml is the source. The other files carry copies because each is read on its own: by the MCP Registry,
Gemini CLI, Cursor, the Claude Code plugin, the Claude Desktop extension and `legato --version`. The script also
turns the changelog's "## Unreleased" section into the new version's section. tests/repo/test_versions.py fails when
any copy differs from pyproject.toml.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VERSION = r'([0-9][0-9A-Za-z.+-]*)'

# (file, regex before the version, text after it, how many times it appears)
PLACES: list[tuple[str, str, str, int]] = [
    ("pyproject.toml", r'(?m)^version = "', '"', 1),
    ("legato/_version.py", r'(?m)^__version__ = "', '"', 1),
    ("server.json", r'"version": "', '"', 2),                  # the server and its PyPI package
    ("gemini-extension.json", r'"version": "', '"', 1),
    (".cursor-plugin/plugin.json", r'"version": "', '"', 1),
    ("plugins/legato/.claude-plugin/plugin.json", r'"version": "', '"', 1),
    ("plugins/legato/.mcp.json", re.escape("legatolabs[mcp]=="), '"', 1),   # the plugin pins the package it runs
    ("mcpb/manifest.json", r'"version": "', '"', 1),
    ("mcpb/pyproject.toml", r'(?m)^version = "', '"', 1),
    ("mcpb/pyproject.toml", re.escape("legatolabs[mcp,local,e2b]=="), '"', 1),
]


def _pattern(before: str, after: str) -> re.Pattern[str]:
    return re.compile(before + VERSION + re.escape(after))


def current(root: Path = ROOT) -> str:
    """The version in pyproject.toml."""
    return _pattern(*PLACES[0][1:3]).search((root / "pyproject.toml").read_text()).group(1)


def found(root: Path = ROOT) -> list[tuple[str, str]]:
    """(file, version) for each place a version is written; a place found the wrong number of times raises."""
    out = []
    for path, before, after, count in PLACES:
        versions = _pattern(before, after).findall((root / path).read_text())
        if len(versions) != count:
            raise ValueError(f"{path}: expected {count} version(s) after {before!r}, found {len(versions)}")
        out += [(path, v) for v in versions]
    return out


def bump(new: str, root: Path = ROOT) -> list[str]:
    """Write `new` into every place and open its changelog section. Returns the files changed."""
    if not re.fullmatch(VERSION, new):
        raise ValueError(f"not a version: {new!r}")
    found(root)                                               # every place is where we expect before writing any
    changed = []
    for path in dict.fromkeys(p for p, *_ in PLACES):
        file = root / path
        text = old = file.read_text()
        for p, before, after, _ in PLACES:
            if p == path:
                text = _pattern(before, after).sub(lambda m: m.string[m.start():m.start(1)] + new + after, text)
        if text != old:
            file.write_text(text)
            changed.append(path)
    log = root / "CHANGELOG.md"
    text = log.read_text()
    if not re.search(rf"(?m)^## {re.escape(new)}$", text):
        if not re.search(r"(?m)^## Unreleased$", text):
            raise ValueError("CHANGELOG.md has no '## Unreleased' section to release")
        log.write_text(re.sub(r"(?m)^## Unreleased$", f"## Unreleased\n\n## {new}", text, count=1))
        changed.append("CHANGELOG.md")
    return changed


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print(__doc__.strip().splitlines()[0], file=sys.stderr)
        return 2
    old = current()
    for path in bump(argv[0]):
        print(f"{path}: {old} -> {argv[0]}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

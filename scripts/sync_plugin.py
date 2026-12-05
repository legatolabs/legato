"""Copy the root skills/ and LICENSE into the Claude Code plugin: python scripts/sync_plugin.py

The plugin folder (plugins/legato) is installed on its own, so it carries copies rather than symlinks: a symlink
checks out as a plain file on Windows without core.symlinks, and some Claude Code versions dropped symlinks that
leave the plugin folder. tests/repo/test_versions.py fails when the copies differ from the root.
"""
from __future__ import annotations

import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugins" / "legato"


def sync(root: Path = ROOT, plugin: Path = PLUGIN) -> None:
    shutil.rmtree(plugin / "skills", ignore_errors=True)
    shutil.copytree(root / "skills", plugin / "skills")
    shutil.copyfile(root / "LICENSE", plugin / "LICENSE")


if __name__ == "__main__":
    sync()

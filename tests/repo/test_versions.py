"""Every place that names the release version agrees with pyproject.toml, and scripts/bump_version.py moves them all."""
import importlib.util
import re
import shutil
from pathlib import Path

import legato

ROOT = Path(__file__).resolve().parents[2]
PLUGIN = ROOT / "plugins" / "legato"

_spec = importlib.util.spec_from_file_location("bump_version", ROOT / "scripts" / "bump_version.py")
bump_version = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bump_version)


def test_versions_agree():
    v = bump_version.current()
    assert legato.__version__ == v
    assert [(path, found) for path, found in bump_version.found() if found != v] == []
    # The release workflow takes the GitHub release notes from this section.
    assert re.search(rf"(?m)^## {re.escape(v)}$", (ROOT / "CHANGELOG.md").read_text())


def test_bump_version_moves_every_place(tmp_path):
    for path in {p for p, *_ in bump_version.PLACES} | {"CHANGELOG.md"}:
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / path, tmp_path / path)
    changed = bump_version.bump("9.8.7", tmp_path)
    assert set(changed) == {p for p, *_ in bump_version.PLACES} | {"CHANGELOG.md"}
    assert {v for _, v in bump_version.found(tmp_path)} == {"9.8.7"}
    log = (tmp_path / "CHANGELOG.md").read_text()
    assert log.index("## Unreleased\n\n## 9.8.7\n") < log.index(f"## {bump_version.current()}\n")
    assert bump_version.bump("9.8.7", tmp_path) == []        # running it twice changes nothing


def test_plugin_copies_match_the_root():
    """The plugin folder is installed on its own, so it carries copies of the root skills and LICENSE.

    After editing skills/ or LICENSE, run `python scripts/sync_plugin.py`."""
    root_skills = sorted(p.relative_to(ROOT / "skills") for p in (ROOT / "skills").rglob("*") if p.is_file())
    plugin_skills = sorted(p.relative_to(PLUGIN / "skills") for p in (PLUGIN / "skills").rglob("*") if p.is_file())
    assert plugin_skills == root_skills
    for rel in root_skills:
        assert (PLUGIN / "skills" / rel).read_bytes() == (ROOT / "skills" / rel).read_bytes(), rel
    assert (PLUGIN / "LICENSE").read_bytes() == (ROOT / "LICENSE").read_bytes()

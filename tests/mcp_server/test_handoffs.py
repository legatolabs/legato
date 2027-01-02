"""legato.mcp_server.handoffs: the record of a finished cloud task, and who claims it."""
from __future__ import annotations

import json
import os

import pytest

pytest.importorskip("mcp")
from legato.mcp_server import handoffs  # noqa: E402


def test_a_record_appears_whole_and_one_claims_it():
    handoffs.FOLDER.mkdir()
    folder = handoffs.write({"id": "a", "answer": "£51.77 \ud800"}, b"a picture")      # half a character is kept as it is
    assert [p.name for p in handoffs.FOLDER.iterdir()] == ["a"] and folder == handoffs.FOLDER / "a"
    assert json.loads((folder / "result.json").read_text()) == {"id": "a", "answer": "£51.77 \ud800"}
    assert (folder / "proof.jpg").read_bytes() == b"a picture"
    assert [handoffs.claim(folder), handoffs.claim(folder)] == [True, False]


def test_nothing_is_written_without_the_apps_folder():
    assert handoffs.write({"id": "a"}, None) is None and not handoffs.FOLDER.exists()


def test_only_the_newest_records_stay(monkeypatch):
    handoffs.FOLDER.mkdir()
    monkeypatch.setattr(handoffs, "KEEP", 2)
    for i, name in enumerate("abc"):
        os.utime(handoffs.write({"id": name}, None), (i, i))
    handoffs.write({"id": "d"}, None)
    assert sorted(p.name for p in handoffs.FOLDER.iterdir()) == ["c", "d"]


def test_a_record_that_is_there_counts_even_when_clearing_old_ones_fails(monkeypatch):
    """Another server can clear the same old record at the same moment: this one's is written, and told of once."""
    handoffs.FOLDER.mkdir()
    (handoffs.FOLDER / "old").mkdir()
    stat = handoffs.Path.stat

    def gone(self, **kw):
        if self.name == "old":
            raise FileNotFoundError(self)
        return stat(self, **kw)
    monkeypatch.setattr(handoffs.Path, "stat", gone)
    assert handoffs.write({"id": "a"}, None) == handoffs.FOLDER / "a"

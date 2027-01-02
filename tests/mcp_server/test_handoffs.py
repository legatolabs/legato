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

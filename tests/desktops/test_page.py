"""legato.desktops.page: the address of the page in front, read from Firefox's history by the script a desktop runs."""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest

from legato.desktops.page import current_page

BABBAGE = ("https://en.wikipedia.org/wiki/Charles_Babbage", "Charles Babbage - Wikipedia")
LOVELACE = ("https://en.wikipedia.org/wiki/Ada_Lovelace", "Ada Lovelace - Wikipedia")


def desktop(tmp_path, visits, window, folder=".mozilla/firefox/x.default"):
    """A home folder with that Firefox history, oldest visit first, and a window with that title in front."""
    profile, bin_ = tmp_path / folder, tmp_path / "bin"
    profile.mkdir(parents=True)
    bin_.mkdir()
    db = sqlite3.connect(profile / "places.sqlite")
    db.executescript("create table moz_places (id integer, url text, title text);"
                     "create table moz_historyvisits (place_id integer, visit_date integer);")
    for i, (url, title) in enumerate(visits, 1):
        db.execute("insert into moz_places values (?, ?, ?)", (i, url, title))
        db.execute("insert into moz_historyvisits values (?, ?)", (i, i))
    db.commit()
    db.close()
    (tmp_path / "window").write_text(window + "\n")
    (bin_ / "xdotool").write_text(f"#!/bin/sh\ncat '{tmp_path}/window'\n")
    (bin_ / "xdotool").chmod(0o755)
    (bin_ / "python3").symlink_to(sys.executable)
    env = {**os.environ, "HOME": str(tmp_path), "PATH": f"{bin_}:{os.environ['PATH']}"}
    return SimpleNamespace(shell=lambda cmd, timeout_s: subprocess.run(
        ["sh", "-c", cmd], capture_output=True, text=True, env=env, timeout=timeout_s).stdout + "[exit 0]")


@pytest.mark.skipif(sys.platform == "win32", reason="the script runs on a Linux desktop")
@pytest.mark.parametrize("visits, window, page", [
    ([LOVELACE, BABBAGE], "Charles Babbage - Wikipedia — Mozilla Firefox", BABBAGE[0]),
    ([LOVELACE, BABBAGE], "Ada Lovelace - Wikipedia — Mozilla Firefox", ""),             # back, or another tab
    ([LOVELACE, BABBAGE], "Terminal", ""),
    ([LOVELACE, ("https://example.com/", None)], "Mozilla Firefox", ""),                   # still loading
    ([("file:///home/user/a.html", "A page")], "A page — Mozilla Firefox", ""),
    ([], "Mozilla Firefox", "")])
def test_the_page_is_the_newest_one_only_when_it_is_in_front(tmp_path, visits, window, page):
    assert current_page(desktop(tmp_path, visits, window)) == page


@pytest.mark.skipif(sys.platform == "win32", reason="the script runs on a Linux desktop")
def test_a_snap_firefox_is_read_too(tmp_path):
    env = desktop(tmp_path, [BABBAGE], "Charles Babbage - Wikipedia — Mozilla Firefox", "snap/firefox/common/.mozilla/p")
    assert current_page(env) == BABBAGE[0]


def test_a_desktop_that_cannot_say_gives_no_page():
    def gone(cmd, timeout_s):
        raise RuntimeError("the desktop went away")
    for env in (SimpleNamespace(), SimpleNamespace(shell=gone), SimpleNamespace(shell=lambda c, t: "python3: not found")):
        assert current_page(env) == ""

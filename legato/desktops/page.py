"""The web page a Linux desktop's Firefox shows, from the browser's own history: an address nobody has to read off the
screen or guess."""
from __future__ import annotations

import json
import logging
import re
import shlex
from typing import Any
from urllib.parse import urlsplit

# Runs on the desktop: the title of the window in front, and the newest page in any Firefox profile. Firefox keeps its
# history locked, so a copy is read.
_SCRIPT = r"""
import glob, json, os, shutil, sqlite3, subprocess, tempfile
newest = (0, "", "")
for root in (".mozilla", ".config/mozilla", "snap/firefox/common/.mozilla"):
    for path in glob.glob(os.path.join(os.path.expanduser("~"), root, "**", "places.sqlite"), recursive=True):
        with tempfile.TemporaryDirectory() as folder:
            for part in glob.glob(path + "*"):
                shutil.copy(part, folder)
            row = sqlite3.connect(os.path.join(folder, "places.sqlite")).execute(
                "select v.visit_date, p.url, p.title from moz_historyvisits v join moz_places p on p.id = v.place_id "
                "order by v.visit_date desc limit 1").fetchone()
        newest = max(newest, tuple(x or "" for x in row or ()))
window = subprocess.run(["xdotool", "getactivewindow", "getwindowname"], capture_output=True, text=True,
                        env={"DISPLAY": ":0", **os.environ}).stdout
print("@@" + json.dumps({"window": window, "url": newest[1], "title": newest[2]}))
"""


def current_page(env: Any, timeout_s: float = 10.0) -> str:
    """The http(s) address of the page in front on `env`, or "" when that is not certain: another app or another tab is in
    front, the browser is not Firefox, or the desktop has no shell."""
    shell = getattr(env, "shell", None)
    if not callable(shell):
        return ""
    try:
        out = shell(f"python3 -c {shlex.quote(_SCRIPT)}", timeout_s)
        seen = json.JSONDecoder().raw_decode(out.split("@@", 1)[1])[0]
    except Exception as e:  # noqa: BLE001 - the task's result never depends on its link
        logging.getLogger(__name__).warning("could not read the page's address: %s", e)
        return ""
    title, window, url = " ".join(seen["title"].split()), " ".join(seen["window"].split()), seen["url"]
    shown = title and re.fullmatch(re.escape(title) + r" [-—] Mozilla Firefox", window)
    return url if shown and urlsplit(url).scheme in ("http", "https") else ""

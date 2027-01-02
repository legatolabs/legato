"""A record of each cloud task that ended after the person walked away, for the Mac app to show. The app makes the folder
at launch, so without one nothing is written. Whoever claims a record first, the app or this server, tells the person."""
from __future__ import annotations

import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

FOLDER = Path.home() / "Library/Application Support/Legato/handoffs"
KEEP = 50                                 # the newest records that stay
WAIT_S = 2.0                              # how long the app has to claim a record


def write(record: dict[str, Any], picture: bytes | None) -> Path | None:
    """`record` as result.json, with the picture beside it, in a folder named by its id that appears whole. None without
    the app's folder. Raises when it can't be written, and leaves nothing."""
    if not FOLDER.is_dir():
        return None
    made, folder = Path(tempfile.mkdtemp(prefix=".new-", dir=FOLDER)), FOLDER / record["id"]
    try:
        (made / "result.json").write_text(json.dumps(record))
        if picture:
            (made / "proof.jpg").write_bytes(picture)        # a PNG under --image-format png: readers go by its bytes
        made.rename(folder)
    except Exception:
        shutil.rmtree(made, ignore_errors=True)
        raise
    try:
        every = sorted((p for p in FOLDER.iterdir() if p.is_dir()), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in every[KEEP:]:
            shutil.rmtree(old, ignore_errors=True)
    except OSError:                              # another server is clearing them too: the next record does the rest
        pass
    return folder


def update(folder: Path, record: dict[str, Any], picture: bytes | None) -> None:
    """Replace the record's picture, then its words: each file whole at any moment, for an app that reads them now."""
    for name, data in (("proof.jpg", picture), ("result.json", json.dumps(record).encode())):
        if data:
            new = folder / f".{name}"
            new.write_bytes(data)
            new.replace(folder / name)


def claim(folder: Path) -> bool:
    """Take the record: True for the one that tells the person, False when it was taken already."""
    try:
        os.close(os.open(folder / "claimed", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    except FileExistsError:
        return False
    return True

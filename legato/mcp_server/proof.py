"""The picture that goes with a finished task's answer: the newest screenshot that shows its figures, read on this Mac. A task
can move on after it found the answer, and then the last screen shows something else."""
from __future__ import annotations

import logging
import re
import time
from collections.abc import Sequence

from legato.loop import plan
from legato.mcp_server.base import to_image

KEEP = 30                                 # a run's newest screenshots, which are looked at
LAST = "The last screen"


def figures(answer: str) -> list[str]:
    """The numbers of two digits or more in `answer`: a single digit is on nearly every screen."""
    return list(dict.fromkeys(re.findall(r"\d[\d.,:]*\d", answer)))


def pick(shots: Sequence[bytes], last: bytes | None, answer: str, limit_s: float = 10.0) -> tuple[bytes | None, str]:
    """The picture for `answer` and its caption, which says what the picture shows: the newest screenshot with every
    figure of the answer, else the one with most of them, else the last screen. shots: oldest first, as PNG."""
    wanted = figures(answer)
    newest_first = ([last] if last else []) + list(reversed(shots))
    if not newest_first:
        return None, ""
    best, shown = newest_first[0], []
    end = time.monotonic() + limit_s
    try:
        for shot in newest_first if wanted else []:
            text = " ".join(line for line, _ in plan.read_lines(shot))
            found = [f for f in wanted if re.search(rf"(?<!\d)(?<!\d[.,:]){re.escape(f)}(?![.,:]?\d)", text)]
            if len(found) > len(shown):
                best, shown = shot, found
            if len(shown) == len(wanted) or time.monotonic() > end:
                break
    except Exception as e:  # noqa: BLE001 - no text reader, or a picture it can't read: the last screen will do
        logging.getLogger(__name__).warning("could not look for the answer on the screenshots: %s", e)
    return (best if best is last else to_image(best).data), _caption(shown)


def _caption(shown: list[str]) -> str:
    if not shown:
        return LAST
    return "Shows " + (", ".join(shown[:-1]) + " and " if len(shown) > 1 else "") + shown[-1]

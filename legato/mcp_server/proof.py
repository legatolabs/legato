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


def pick(shots: Sequence[bytes], last: bytes | None, answer: str, task: str = "",
         limit_s: float = 10.0) -> tuple[bytes | None, str, str]:
    """The picture for `answer`, its caption, and a doubt. The picture is the newest screenshot with every figure of the
    answer, else the one with most of them, else the last screen; the caption says what it shows. The doubt names the
    figures that are on no screenshot of the run and not in the task ("" when there are none, or not all of it was read).
    shots: oldest first, as PNG."""
    wanted = figures(answer)
    newest_first = ([last] if last else []) + list(reversed(shots))
    if not newest_first:
        return None, "", ""
    best, shown, seen = newest_first[0], [], set(_on(task, wanted))
    end, read = time.monotonic() + limit_s, 0
    try:
        for shot in newest_first if wanted else []:
            found = _on(" ".join(line for line, _ in plan.read_lines(shot)), wanted)
            read += 1
            seen.update(found)
            if len(found) > len(shown):
                best, shown = shot, found
            if len(shown) == len(wanted) or time.monotonic() > end:
                break
    except Exception as e:  # noqa: BLE001 - no text reader, or a picture it can't read: the last screen will do
        logging.getLogger(__name__).warning("could not look for the answer on the screenshots: %s", e)
    unseen = [f for f in wanted if f not in seen] if read == len(newest_first) and shots and len(shots) < KEEP else []
    return (best if best is last else to_image(best).data), _caption(shown), _doubt(unseen)


def _on(text: str, wanted: list[str]) -> list[str]:
    """The figures that are in `text` as whole numbers; "1,000" and "1000" are the same."""
    plain = lambda s: re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", s)  # noqa: E731
    return [f for f in wanted if re.search(rf"(?<!\d)(?<!\d[.,:]){re.escape(plain(f))}(?![.,:]?\d)", plain(text))]


def _caption(shown: list[str]) -> str:
    if not shown:
        return LAST
    return f"Shows {_list(shown)}"


def _doubt(unseen: list[str]) -> str:
    if not unseen:
        return ""
    return f"{_list(unseen)} {'is' if len(unseen) == 1 else 'are'} not on any screen it saw. Check before you rely on it."


def _list(items: list[str]) -> str:
    return (", ".join(items[:-1]) + " and " if len(items) > 1 else "") + items[-1]

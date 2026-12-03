"""What a long task must get right, kept by the harness rather than in the planner's memory.

Each planner call carries `requirements`: items {id, text, values, status, evidence}. The harness merges them by id
and never drops one: an item leaves only with status "cancelled" and the message that cancelled it (cancelled_by).
The whole list is shown again at every call, ahead of what has run. `values` holds the exact strings the task turns
on (a ticker, figures, recipients, a file name); a step {"type_value": "R1.ticker"} types the stored string, so it
is never written again from memory. A value listed in `read` must appear in text the agent got back (a command's
output, a read outline, a script's result). Once there are requirements, done is refused while any is neither
verified with evidence nor cancelled, at most MAX_REFUSALS times a run.
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Any

STATUSES = ("todo", "doing", "done", "verified", "cancelled")
MAX_REFUSALS = 3
WATCH_ID = "R-watch"
WATCH_TEXT = "re-check where instructions arrive"
# Task words that say instructions may change while it runs
WATCH = re.compile(r"\b(may|might|could|can) (change|update|revise|amend)\b|\bkeep (an eye on|watching|checking)\b|"
                   r"\bwatch (for|the)\b|\bfurther instructions\b|\bnew instructions\b|\bchanges? (to|in) the plan\b",
                   re.I)

SCHEMA: dict = {
    "type": "array", "description": "the task's requirements: send new or changed items by id, the harness keeps them all",
    "items": {"type": "object", "required": ["id"], "properties": {
        "id": {"type": "string", "description": "R1, R2, ..."},
        "text": {"type": "string", "description": "what must be true when the task is done"},
        "values": {"type": "object", "additionalProperties": {"type": "string"},
                   "description": "exact strings this item turns on (ticker, figures, recipients, file names)"},
        "read": {"type": "array", "items": {"type": "string"},
                 "description": "keys of values copied from text you read (a command's output, a read, a script)"},
        "status": {"type": "string", "enum": list(STATUSES)},
        "evidence": {"type": "string", "description": "for verified: what you read back that shows it"},
        "cancelled_by": {"type": "string", "description": "for cancelled: the message that cancelled it"}}}}

NOTE = """
Keep the task's requirements in `requirements` on every call: one item per thing that must be true at the end \
({{"id": "R1", "text": "...", "values": {{"ticker": "..."}}, "status": "todo"}}), with the exact strings it turns on \
in `values`. The harness keeps the list and shows it to you at every call: send only new or changed items, by id. \
Never drop one; when a newer instruction cancels it, send status "cancelled" with "cancelled_by" quoting that \
instruction. A newer instruction (an email, a chat, a file, the person) is merged in as new or edited items; never undo \
an item that is done unless a newer instruction edits or cancels it. Statuses: todo, doing, done, verified (read back, \
with what you read in "evidence"), cancelled. List a value's key in "read" only when you copied it from text you read. \
To type a stored value, use {action} instead of writing it again. done is refused while an item is neither verified nor \
cancelled."""


@dataclass
class Requirement:
    """One thing the task must get right."""
    id: str
    text: str
    values: dict[str, str] = field(default_factory=dict)
    status: str = "todo"
    evidence: str = ""
    cancelled_by: str = ""
    read: list[str] = field(default_factory=list)     # keys of values found in text the agent read


def watches(task: str) -> bool:
    """Whether the task says its instructions may change while it runs."""
    return bool(WATCH.search(task or ""))


def _limit(n: int) -> int:
    return 1 if n < 6 else 2


def _windows(text: str, n: int) -> list[str]:
    """Every n-character piece of text that starts and ends at a word boundary."""
    out = []
    for i in range(len(text) - n + 1):
        if (i and text[i - 1].isalnum() and text[i].isalnum()) or \
                (i + n < len(text) and text[i + n].isalnum() and text[i + n - 1].isalnum()):
            continue
        out.append(text[i:i + n])
    return out


def _near(value: str, text: str) -> str | None:
    """A piece of text close to `value` but not equal to it (same length, 1-2 characters off, or only in case)."""
    if len(value) < 3 or value in text:
        return None
    best = None
    for w in _windows(text, len(value)):
        if w.lower() == value.lower():
            return w
        d = sum(a != b for a, b in zip(w.lower(), value.lower()))
        if d <= _limit(len(value)) and (best is None or d < best[0]):
            best = (d, w)
    return best[1] if best else None


def check_strings(haystack: str, expected: list[str]) -> dict:
    """Which expected strings are in haystack exactly ("present"), and which are not ("missing"); "near" maps a
    missing one to the close miss found instead (KSTR for KSTL)."""
    out: dict[str, Any] = {"present": [], "missing": [], "near": {}}
    for e in expected:
        if e in haystack:
            out["present"].append(e)
            continue
        out["missing"].append(e)
        found = _near(e, haystack)
        if found is not None:
            out["near"][e] = found
    return out


class Requirements:
    """The run's requirements list (see the module docstring)."""

    def __init__(self, watch: bool = False):
        self.items: dict[str, Requirement] = {}
        self.watch = watch               # the task says instructions may change: a last item to re-check them
        self.seen: list[str] = []        # text the agent got back this run, where a "read" value must appear
        self.refused = 0                 # done calls refused

    def __bool__(self) -> bool:
        return bool(self.items)

    def observe(self, text: str) -> None:
        """Text the agent read (a command's output, an outline, a script's result)."""
        if text:
            self.seen.append(str(text))

    def merge(self, items: list[dict]) -> list[str]:
        """Merge items by id; returns warnings for what was not taken."""
        warn: list[str] = []
        if isinstance(items, dict):
            items = [items]
        for raw in items if isinstance(items, list) else []:
            if not isinstance(raw, dict) or not str(raw.get("id") or "").strip():
                warn.append(f"a requirement without an id was not kept: {str(raw)[:80]}")
                continue
            rid = str(raw["id"]).strip()
            r = self.items.get(rid)
            edited = False
            if r is None:
                r = self.items[rid] = Requirement(rid, str(raw.get("text") or "").strip())
            elif str(raw.get("text") or "").strip() and str(raw["text"]).strip() != r.text:
                r.text, edited = str(raw["text"]).strip(), True
            if isinstance(raw.get("values"), dict):
                for k, v in raw["values"].items():
                    if v is None or r.values.get(str(k)) == str(v):
                        continue
                    if str(k) in r.read:
                        r.read.remove(str(k))
                    r.values[str(k)], edited = str(v), True
            evidence = str(raw.get("evidence") or "").strip()[:500]
            if evidence:
                r.evidence = evidence
            elif edited or str(raw.get("status") or "").strip().lower() in ("todo", "doing", "done"):
                r.evidence = ""                 # what was read back no longer shows this item
                if edited and r.status == "verified":
                    r.status = "doing"
            read = raw.get("read")
            for k in ([read] if isinstance(read, str) else read if isinstance(read, list) else []):
                k = str(k)
                if k not in r.values:
                    warn.append(f'{rid}: "read" names {k}, which is not in its values')
                elif not any(r.values[k] in t for t in self.seen):
                    warn.append(f'{rid}.{k} = "{r.values[k]}" is marked read, but nothing read this run has that '
                                f"exact string: read it again and copy it exactly")
                elif k not in r.read:
                    r.read.append(k)
            status = raw.get("status")
            if status is None:
                continue
            status = str(status).strip().lower()
            if status not in STATUSES:
                warn.append(f'{rid}: unknown status "{status}" (one of {", ".join(STATUSES)})')
            elif status == "cancelled":
                by = str(raw.get("cancelled_by") or "").strip()
                if not by:
                    warn.append(f"{rid} was not cancelled: an item leaves only with cancelled_by, the message that "
                                "cancelled it")
                else:
                    r.status, r.cancelled_by = "cancelled", by[:300]
            elif status == "verified" and not r.evidence:
                if r.status not in ("verified",):
                    r.status = "done"
                warn.append(f'{rid} is not verified without evidence: read it back and say what you read in "evidence"')
            else:
                r.status = status
                if status != "cancelled":
                    r.cancelled_by = ""
        if self.items and self.watch and WATCH_ID not in self.items:
            self.items[WATCH_ID] = Requirement(WATCH_ID, WATCH_TEXT + " (the task says they may change): look "
                                               "there once more just before done")
        return warn

    def open(self) -> list[Requirement]:
        """Items neither verified nor cancelled."""
        return [r for r in self.items.values() if r.status not in ("verified", "cancelled")]

    def value(self, ref: str) -> str | None:
        """The stored value for "R1.ticker", or None."""
        ref = str(ref or "").strip()
        for i, ch in enumerate(ref):
            if ch == ".":
                r = self.items.get(ref[:i])
                if r is not None and ref[i + 1:] in r.values:
                    return r.values[ref[i + 1:]]
        return None

    def near_misses(self, text: str) -> list[str]:
        """Warnings for text close to a stored value but not equal to it (KSTR typed where R1.ticker is KSTL)."""
        out = []
        for r in self.items.values():
            if r.status == "cancelled":
                continue
            for k, v in r.values.items():
                found = _near(v, str(text or ""))
                if found is not None:
                    out.append(f'typed "{found}", close to but not {r.id}.{k} = "{v}": check it, or type it with '
                               f'type_value "{r.id}.{k}"')
        return out

    def _line(self, r: Requirement) -> str:
        vals = ", ".join(f'{k}="{v}"' + (" (read)" if k in r.read else "") for k, v in r.values.items())
        tail = f"; values: {vals}" if vals else ""
        if r.evidence:
            tail += f"; evidence: {r.evidence}"
        if r.cancelled_by:
            tail += f"; cancelled by: {r.cancelled_by}"
        return f"- {r.id} [{r.status}] {r.text}{tail}"

    def pinned(self) -> str:
        """The list as the planner sees it at every call ("" while there is none)."""
        if not self.items:
            return ""
        return ("Requirements (kept for you; send changes by id):\n" +
                "\n".join(self._line(r) for r in self.items.values()))

    def gate(self) -> str | None:
        """Called when the planner says done: why done is refused, or None to take it. Refuses at most
        MAX_REFUSALS times a run."""
        left = self.open()
        if not left or self.refused >= MAX_REFUSALS:
            return None
        self.refused += 1
        return ("done was refused: these requirements are not verified yet:\n" +
                "\n".join(self._line(r) for r in left) +
                '\nRead each one back, then send it with status "verified" and what you read in "evidence" (or '
                '"cancelled" with cancelled_by), and say done again.')

    def summary(self) -> str:
        """One line per item: its status, text and evidence (for the final answer)."""
        return "\n".join(f"{r.id} {r.status}: {r.text}" + (f" (evidence: {r.evidence})" if r.evidence else "") +
                         (f" (cancelled by: {r.cancelled_by})" if r.cancelled_by else "")
                         for r in self.items.values())

    def to_list(self) -> list[dict]:
        return [asdict(r) for r in self.items.values()]


UNDO_KEYS = re.compile(r"(?:ctrl|cmd|command|super|meta)\s*\+\s*z\b", re.I)


def undos(keys: str) -> int:
    """How many undo keys (ctrl+z, cmd+z) a key step sends; ctrl+shift+z (redo) is not one."""
    return len(UNDO_KEYS.findall(str(keys or "")))


UNDO_NOTE = ("you undid done work ({n} undo keys in one batch): say which requirement changed and the instruction that "
             "changed it, or redo it")

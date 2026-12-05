"""A long multi-app task, the same everywhere: read values from a file, type them into two editors, save both, take
a new instruction that arrives mid-run as a file, verify the saved files, then done.

`steps(...)` is the script a fake planner follows, as plain dicts; `point_call` and `plan_call` turn one step into a
reply for the `act` tool (legato.loop.point) or the `plan` tool (plan mode). tests/loop/test_long_task_e2e.py runs it on a fake
desktop, tests/manual/desktop/long_task_smoke.py on real windows.
"""
from __future__ import annotations

import json

DEAL = "Ticker: KSTL\nPrice: 41.50\n"
UPDATE = "Change of plan: the price is now 42.10. Also add the owner, Gull Partners, at the end of the deck line.\n"
SHEET_LINE, DECK_LINE = "KSTL 42.10", "KSTL 42.10 Gull Partners"
TASK = ("Copy the ticker and the price from the file {deal} into the window {sheet} and into the window {deck}, as one "
        "line in each (the ticker, a space, the price), and save both. The instructions may change while you work: "
        "a newer one would arrive as the file {update}.")


def steps(*, read, sheet: str, deck: str, deal: str, update: str, sheet_file: str, deck_file: str,
          save: list, clear: list, sleep: str, bounce: list | None = None, inbox: str | None = None) -> list[dict]:
    """The planner's replies in order: each {"status", "actions", "requirements"?, "answer"?}. read(path) is the shell
    command that prints a file; save and clear the keys that save and empty the focused editor; sleep a command that
    outlasts a 2 s timeout; bounce (optional) click actions that only switch windows, one batch each; inbox (optional)
    a window to bring up before reading the new instruction (a file manager on the inbox folder)."""
    look = [{"focus": inbox}] if inbox else []
    both = {"ticker": "KSTL", "price": "41.50"}
    out = [
        {"status": "continue", "actions": [{"shell": read(deal)}],
         "requirements": [{"id": "R1", "text": f"ticker and price on one line in {sheet}, saved", "values": dict(both)},
                          {"id": "R2", "text": f"ticker and price on one line in {deck}, saved",
                           "values": dict(both)}]},
        {"status": "continue",
         "actions": [{"focus": sheet}, *clear, {"type_value": "R1.ticker"}, {"type": " "}, {"type_value": "R1.price"},
                     *save],
         "requirements": [{"id": "R1", "read": ["ticker", "price"], "status": "doing"},
                          {"id": "R2", "read": ["ticker", "price"]}]},
        {"status": "continue",       # the price typed from memory, one digit off: the harness warns
         "actions": [{"focus": deck}, *clear, {"type_value": "R2.ticker"}, {"type": " "}, {"type": "41.60"}, *save,
                     {"shell": sleep, "timeout_s": 2}],
         "requirements": [{"id": "R1", "status": "done"}, {"id": "R2", "status": "doing"}]},
    ]
    out += [{"status": "continue", "actions": [c]} for c in bounce or []]
    out += [
        {"status": "done", "actions": [], "answer": "both saved",          # too early: refused
         "requirements": [{"id": "R2", "status": "done"}]},
        {"status": "continue", "actions": [*look, {"shell": read(update)}]},
        {"status": "continue",
         "actions": [{"focus": sheet}, *clear, {"type_value": "R1.ticker"}, {"type": " "}, {"type_value": "R1.price"},
                     *save],
         "requirements": [{"id": "R1", "values": {"price": "42.10"}, "read": ["price"], "status": "done"},
                          {"id": "R2", "values": {"price": "42.10"}, "read": ["price"], "status": "doing"},
                          {"id": "R3", "text": f"owner at the end of the line in {deck}",
                           "values": {"owner": "Gull Partners"}, "read": ["owner"]}]},
        {"status": "continue",
         "actions": [{"focus": deck}, *clear, {"type_value": "R2.ticker"}, {"type": " "}, {"type_value": "R2.price"},
                     {"type": " "}, {"type_value": "R3.owner"}, *save],
         "requirements": [{"id": "R2", "status": "done"}, {"id": "R3", "status": "done"}]},
        {"status": "continue", "actions": [{"shell": read(sheet_file)}, {"shell": read(deck_file)},
                                           {"shell": read(update)}]},
        {"status": "done", "actions": [], "answer": "both files saved with the new price",
         "requirements": [{"id": "R1", "status": "verified", "evidence": f"{sheet_file} reads {SHEET_LINE}"},
                          {"id": "R2", "status": "verified", "evidence": f"{deck_file} reads {DECK_LINE}"},
                          {"id": "R3", "status": "verified", "evidence": f"{deck_file} ends with Gull Partners"},
                          {"id": "R-watch", "status": "verified", "evidence": f"{update} is unchanged"}]},
    ]
    return out


def _rec(name: str, args: dict) -> dict:
    return {"content": "", "finish_reason": "tool_calls", "s": 0.01, "usage": {"prompt": 1, "completion": 1},
            "tool_calls": [{"id": "c", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}


def point_call(step: dict) -> dict:
    """A step as a reply to the `act` tool."""
    return _rec("act", {k: v for k, v in step.items() if k in ("status", "actions", "requirements", "answer")})


def _plan_step(a: dict) -> dict:
    if "shell" in a:
        return {"action": "shell", "command": a["shell"], **({"timeout_s": a["timeout_s"]} if "timeout_s" in a else {})}
    if "focus" in a:
        return {"action": "focus", "text": a["focus"]}
    if "type_value" in a:
        return {"action": "type_value", "ref": a["type_value"]}
    if "type" in a:
        return {"action": "type", "text": a["type"]}
    if "key" in a:
        return {"action": "key", "keys": a["key"]}
    return {"action": "left_click", "coordinate": a["coordinate"]}


def plan_call(step: dict) -> dict:
    """A step as a reply to the `plan` tool."""
    plan = [_plan_step(a) for a in step["actions"]]
    if step["status"] == "done":
        plan.append({"action": "done", "text": step.get("answer", "")})
    args = {"steps": plan, **({"requirements": step["requirements"]} if "requirements" in step else {})}
    return _rec("plan", args)


class Scripted:
    """A fake model client: the canned replies in order, and every request it was sent."""

    def __init__(self, replies: list):
        self.replies, self.sent = list(replies), []

    def chat(self, messages, **kw) -> dict:
        self.sent.append(messages)
        assert self.replies, "the model was called more often than the script expects"
        return self.replies.pop(0)

    def texts(self) -> list[str]:
        """Each request as one string (what the planner was shown)."""
        return [json.dumps(m, ensure_ascii=False) for m in self.sent]

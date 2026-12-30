"""A long multi-app task end to end through the real loops, on a fake desktop with two editor windows: a scripted
planner reads values with the shell, keeps them as requirements, types them with type_value, takes a new instruction
that arrives mid-run, is refused an early done, is warned of a near miss, verifies and is let finish. Point mode,
plan mode, and desktop_run_task over MCP. The same script runs on real desktops in tests/manual/desktop/long_task_smoke.py.
"""
from __future__ import annotations

import asyncio
import base64
import struct
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "manual" / "desktop"))
import legato  # noqa: E402
from legato.agent import guarded_shell  # noqa: E402
from legato.loop.bounce import SWITCH_NOTE  # noqa: E402
from legato.loop.delegate import Planner  # noqa: E402
from legato.loop.requirements import check_strings  # noqa: E402
from legato.rl.fake import tiny_png  # noqa: E402
from legato.tools import TIMED_OUT  # noqa: E402
from long_task_scenario import (DEAL, DECK_LINE, SHEET_LINE, TASK, UPDATE, Scripted, plan_call,  # noqa: E402
                                point_call, steps)

SHEET, DECK = "legato-sheet", "legato-deck"
NAMES = {"deal": "inbox/deal.txt", "update": "inbox/update.txt", "sheet_file": "sheet.txt", "deck_file": "deck.txt"}


class Desk:
    """Two editor windows side by side (the sheet on the left, the deck on the right) and a folder of files. ctrl+a
    selects the focused editor's text, so the next typing replaces it; ctrl+s saves it. The new instruction file
    appears once the sheet is first saved."""

    def __init__(self):
        self.text, self.front, self.selected = {SHEET: "", DECK: ""}, SHEET, False
        self.files = {NAMES["deal"]: DEAL}
        self.saves = 0
        self.shades: dict[tuple[str, str], int] = {}        # one per screen seen: hash() can give two the same

    def screenshot(self) -> bytes:
        png = tiny_png(self.shades.setdefault((self.front, self.text[self.front]), len(self.shades)), w=8, h=8)
        return png[:16] + struct.pack(">II", 1000, 500) + png[24:]

    def execute(self, a) -> None:
        if a.type.endswith("click"):
            self.front = SHEET if a.x < 500 else DECK
        elif a.type == "type":
            self.text[self.front] = (a.text if self.selected else self.text[self.front] + a.text)
            self.selected = False
        elif a.type == "key" and a.keys == "ctrl+a":
            self.selected = True
        elif a.type == "key" and a.keys == "ctrl+s":
            self.files[NAMES["sheet_file"] if self.front == SHEET else NAMES["deck_file"]] = self.text[self.front]
            self.saves += 1
            if self.front == SHEET:
                self.files.setdefault(NAMES["update"], UPDATE)

    def focus_window(self, title: str) -> str:
        hit = [w for w in self.text if title.lower() in w]
        if not hit:
            return f"not found: {title}; open windows: {', '.join(self.text)}"
        self.front, self.selected = hit[0], False
        return f"focused {hit[0]}"

    def shell(self, cmd: str, timeout_s: float = 30.0) -> str:
        if cmd.startswith("sleep"):
            return f"[exit timeout after {min(timeout_s, 2):g} s]"
        if cmd.startswith("base64 < "):
            path = cmd.split()[2].strip("'")
            return base64.b64encode(self.files[path].encode()).decode() + "\n[exit 0]"
        path = cmd.split(maxsplit=1)[1]
        return f"{self.files[path]}\n[exit 0]" if path in self.files else f"cat: {path}: No such file\n[exit 1]"

    def env(self):
        e = legato.attach(screenshot=self.screenshot, execute=self.execute, fixed_wait_s=0.0)
        e.focus_window, e.foreground, e.shell = self.focus_window, lambda: self.front, self.shell
        return e


def script(bounce: list | None = None) -> list[dict]:
    return steps(read=lambda p: f"cat {p}", sheet=SHEET, deck=DECK, **NAMES, save=[{"key": "ctrl+s"}],
                 clear=[{"key": "ctrl+a"}], sleep="sleep 30", bounce=bounce)


def task() -> str:
    return TASK.format(sheet=SHEET, deck=DECK, deal=NAMES["deal"], update=NAMES["update"])


def check_run(res, desk: Desk, sent: list[str]) -> None:
    assert res.done and res.status == "done", res.error
    assert desk.files[NAMES["sheet_file"]] == SHEET_LINE and desk.files[NAMES["deck_file"]] == DECK_LINE
    assert check_strings(desk.files[NAMES["deck_file"]], ["KSTL", "42.10", "Gull Partners"])["missing"] == []
    reqs = {r["id"]: r for r in res.requirements}
    assert list(reqs) == ["R1", "R2", "R-watch", "R3"] and all(r["status"] == "verified" for r in reqs.values())
    assert reqs["R1"]["values"] == {"ticker": "KSTL", "price": "42.10"}
    assert reqs["R3"]["values"] == {"owner": "Gull Partners"}
    assert res.refused_done == 1
    assert res.stats["shell_timeouts"] == 1
    assert res.answer.startswith("both files saved with the new price\n\nRequirements:\nR1 verified:")
    assert (f"R2 verified: ticker and price on one line in {DECK}, saved (evidence: deck.txt reads {DECK_LINE})"
            in res.answer)
    i = next(n for n, s in enumerate(sent) if "41.60" in s and "close to but not" in s)
    assert 'typed \\"41.60\\", close to but not R1.price = \\"41.50\\"' in sent[i]
    assert TIMED_OUT.format(s=2) in sent[i]
    refused = next(s for s in sent if "done was refused" in s)
    assert "R-watch" in refused
    after = next(s for s in sent if "Change of plan" in s)               # the new instruction was read ...
    assert "- R1 [done]" in after and "- R2 [done]" in after              # ... with the earlier items still there
    assert sent[-1].count("R3") >= 1 and 'price=\\"42.10\\" (read)' in sent[-1]


def test_point_mode_long_task_on_two_windows():
    desk = Desk()
    clicks = [{"click": "the deck window"}, {"click": "the sheet window"}] * 2
    planner = Scripted([point_call(s) for s in script(bounce=clicks)])
    pointer = Scripted([{"content": "", "finish_reason": "tool_calls", "s": 0.01, "usage": {},
                        "tool_calls": [{"type": "function", "function": {
                            "name": "point", "arguments": f'{{"found": true, "coordinate": [{x}, 250]}}'}}]}
                        for x in (800, 200, 800, 200)])
    p = Planner("planner", "http://x/v1", client=planner, style="point")
    h = legato.Harness("pointer", "http://x/v1", planner=p, tools=[guarded_shell(desk, None)])
    h.client = pointer
    res = h.run(task(), desk.env(), max_steps=60)
    sent = planner.texts()
    check_run(res, desk, sent)
    assert any(SWITCH_NOTE in s for s in sent) and res.stats["switch_only_s"] > 0
    assert set(res.stats["per_app_s"]) == {SHEET, DECK}


def test_plan_mode_long_task_on_two_windows():
    desk = Desk()
    clicks = [{"coordinate": [800, 500]}, {"coordinate": [200, 500]}] * 2
    model = Scripted([plan_call(s) for s in script(bounce=clicks)])
    h = legato.Harness("m", "http://x/v1", plan=True, tools=[guarded_shell(desk, None)])
    h.client = model
    res = h.run(task(), desk.env(), max_steps=30)
    sent = model.texts()
    check_run(res, desk, sent)
    assert any(SWITCH_NOTE in s for s in sent) and res.stats["switch_only_s"] > 0


def test_desktop_run_task_with_seeded_requirements_then_focus_and_verify(monkeypatch):
    pytest.importorskip("mcp")
    import legato.agent
    from legato.mcp_server import build_server
    from test_mcp import a_model
    a_model(monkeypatch)
    desk = Desk()
    planner = Scripted([point_call(s) for s in script()[1:]])     # the caller gave R1 and R2, not the first read
    seeded = [{"id": "R1", "text": f"ticker and price on one line in {SHEET}, saved",
               "values": {"ticker": "KSTL", "price": "41.50"}},
              {"id": "R2", "text": f"ticker and price on one line in {DECK}, saved",
               "values": {"ticker": "KSTL", "price": "41.50"}}]

    def agent_for(env, **kw):
        h = legato.Harness("small", "http://x/v1", planner=Planner("big", "http://x/v1", client=planner, style="point"),
                           tools=[guarded_shell(desk, None)])
        h.client = Scripted([])
        return h
    monkeypatch.setattr(legato.agent, "agent_for", agent_for)
    srv = build_server(lambda res: (None, desk.env()))
    desk.files["seen"] = DEAL                                    # read markers need the values in text read this run

    async def go():
        did = (await srv.call_tool("desktop_open", {})).content[0].text.split()[1]
        run = await srv.call_tool("desktop_run_task", {"desktop_id": did, "task": task(), "requirements": seeded})
        focused = await srv.call_tool("desktop_focus", {"desktop_id": did, "window": "deck"})
        verified = await srv.call_tool("desktop_verify", {"desktop_id": did, "file": NAMES["deck_file"],
                                                          "expect": ["KSTL", "42.10", "Gull Partners", "42.20"]})
        return run, focused, verified
    run, focused, verified = asyncio.run(go())
    out = run.structured_content
    assert out["status"] == "done", run.content[0].text
    assert out["refused_done"] == 1 and out["unverified"] == []
    assert [(r["id"], r["status"]) for r in out["requirements"]] == [
        ("R1", "verified"), ("R2", "verified"), ("R-watch", "verified"), ("R3", "verified")]
    assert out["requirements"][1]["values"] == {"ticker": "KSTL", "price": "42.10"}
    assert out["stats"]["shell_timeouts"] == 1
    assert '- R1 [todo] ticker and price on one line in legato-sheet, saved' in planner.texts()[0]
    assert focused.content[0].text == f"focused {DECK}"
    assert verified.content[0].text.startswith("3 of 4 present in deck.txt") and "close miss '42.10'" in \
        verified.content[0].text

"""legato.requirements: the requirements list, exact values and the done gate, alone and in both loops."""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import legato  # noqa: E402
from legato.loop import plan as plans  # noqa: E402
from legato.desktops.env import Env  # noqa: E402
from legato.loop.requirements import MAX_REFUSALS, WATCH_ID, Requirements, check_strings, undos, watches  # noqa: E402
from legato.tools import Tool  # noqa: E402
from test_point import Scripted, act, call, desktop, harness, rec  # noqa: E402


def test_merge_keeps_every_item_by_id_and_drops_one_only_when_cancelled_by_a_message():
    r = Requirements()
    assert r.merge([{"id": "R1", "text": "ticker in the deck", "values": {"ticker": "KSTL"}},
                    {"id": "R2", "text": "row for Gull", "values": {"name": "Gull"}}]) == []
    assert r.merge([{"id": "R1", "status": "done"}]) == []        # an update by id keeps the rest
    assert (r.items["R1"].text, r.items["R1"].values, r.items["R1"].status) == ("ticker in the deck", {"ticker": "KSTL"}, "done")
    warn = r.merge([{"id": "R2", "status": "cancelled"}])
    assert "R2 was not cancelled" in warn[0] and r.items["R2"].status == "todo"
    assert r.merge([{"id": "R2", "status": "cancelled", "cancelled_by": "email 2: drop Gull"}]) == []
    assert [x.id for x in r.open()] == ["R1"] and len(r.to_list()) == 2
    assert r.to_list()[1]["cancelled_by"] == "email 2: drop Gull"
    assert "without an id" in r.merge([{"text": "x"}])[0]
    assert "unknown status" in r.merge([{"id": "R1", "status": "finished"}])[0]
    assert "not verified without evidence" in r.merge([{"id": "R1", "status": "verified"}])[0]
    assert r.items["R1"].status == "done"
    assert r.merge([{"id": "R1", "status": "verified", "evidence": "slide 2 reads KSTL"}]) == [] and not r.open()
    r.merge([{"id": "R1", "values": {"ticker": "KSTX"}}])             # an edit undoes the verification
    assert (r.items["R1"].status, r.items["R1"].evidence) == ("doing", "")
    assert "not verified without evidence" in r.merge([{"id": "R1", "status": "verified"}])[0]


def test_pinned_value_refs_and_read_markers():
    r = Requirements()
    assert r.pinned() == "" and not r
    r.observe("Ticker: KSTL\n[exit 0]")
    assert r.merge([{"id": "R1", "text": "ticker", "values": {"ticker": "KSTL", "fig": "4.2"}, "read": ["ticker", "fig"]}]) \
        == ['R1.fig = "4.2" is marked read, but nothing read this run has that exact string: read it again and copy it exactly']
    assert r.pinned() == ('Requirements (kept for you; send changes by id):\n'
                          '- R1 [todo] ticker; values: ticker="KSTL" (read), fig="4.2"')
    assert r.value("R1.ticker") == "KSTL" and r.value("R1.nope") is None and r.value("R9.ticker") is None
    r.merge([{"id": "R1.a", "text": "dotted id", "values": {"b": "x"}}])
    assert r.value("R1.a.b") == "x"


def test_near_misses_and_check_strings():
    r = Requirements()
    r.merge([{"id": "R1", "text": "ticker", "values": {"ticker": "KSTL", "to": "ana@example.com"}}])
    assert r.near_misses("KSTL") == [] and r.near_misses("unrelated text") == []
    assert r.near_misses("buy KSTR now") == ['typed "KSTR", close to but not R1.ticker = "KSTL": check it, or type it '
                                             'with type_value "R1.ticker"']
    assert "kstl" in r.near_misses("kstl")[0]
    assert 'typed "ana@exampel.com"' in r.near_misses("ana@exampel.com")[0]
    got = check_strings("Deal: KSTR, total 4.2m", ["4.2m", "KSTL", "Gull"])
    assert got == {"present": ["4.2m"], "missing": ["KSTL", "Gull"], "near": {"KSTL": "KSTR"}}


def test_the_done_gate_refuses_until_verified_and_at_most_max_refusals_times():
    r = Requirements()
    assert r.gate() is None
    r.merge([{"id": "R1", "text": "ticker", "values": {"ticker": "KSTL"}, "status": "done"}])
    why = r.gate()
    assert why.startswith("done was refused") and "- R1 [done] ticker" in why and r.refused == 1
    r.merge([{"id": "R1", "status": "verified", "evidence": "read back KSTL"}])
    assert r.gate() is None and r.summary() == "R1 verified: ticker (evidence: read back KSTL)"
    r.merge([{"id": "R2", "text": "send it"}])
    assert [r.gate() is not None for _ in range(MAX_REFUSALS + 1)] == [True] * (MAX_REFUSALS - 1) + [False, False]
    assert r.refused == MAX_REFUSALS


def test_a_task_that_may_change_gets_a_last_item_to_recheck_and_undo_keys_are_counted():
    assert watches("the MD may change the plan, keep an eye on email") and not watches("make a deck")
    r = Requirements(watch=True)
    r.merge([{"id": "R1", "text": "x", "status": "verified", "evidence": "e"}])
    assert [x.id for x in r.open()] == [WATCH_ID] and "re-check where instructions arrive" in r.gate()
    assert undos("ctrl+z ctrl+z cmd+z") == 3 and undos("ctrl+shift+z") == 0 and undos("ctrl+a") == 0


def test_the_base_desktop_cannot_focus_a_window():
    assert Env.focus_window(legato.attach(screenshot=lambda: b"", execute=lambda a: None), "Excel") == \
        "focus_window is not available on this desktop"


def acting(status: str, actions: list, requirements: list | None = None, **kw) -> dict:
    args = {"status": status, "actions": actions, **kw}
    if requirements is not None:
        args["requirements"] = requirements
    return rec([call("act", args)])


class Focusing:
    def __init__(self, env):
        self.env, self.asked = env, []

    def __getattr__(self, k):
        return getattr(self.env, k)

    def focus_window(self, title: str) -> str:
        self.asked.append(title)
        return f"focused {title}"


def files(out: dict, ran: list) -> Tool:
    return Tool("bash", "a shell", {"type": "object", "properties": {"command": {"type": "string"}}},
                lambda a: (ran.append(a["command"]), out[a["command"]])[1])


def test_point_mode_keeps_requirements_types_values_gates_done_and_takes_a_new_instruction():
    from legato.loop.delegate import Planner
    ran, log = [], []
    sh = files({"cat inbox/1.txt": "Ticker is KSTL\n[exit 0]", "cat inbox/2.txt": "Also add the Gull row\n[exit 0]"}, ran)
    script = [
        acting("continue", [{"shell": "cat inbox/1.txt"}],
               [{"id": "R1", "text": "ticker in the sheet", "values": {"ticker": "KSTL"}}]),
        acting("continue", [{"focus": "Sheet"}, {"type_value": "R1.ticker"}, {"type": "KSTR"},
                            {"shell": "cat inbox/2.txt"}], [{"id": "R1", "read": ["ticker"]}]),
        acting("done", [], [{"id": "R2", "text": "Gull row", "values": {"name": "Gull"}}, {"id": "R1", "status": "done"}]),
        acting("continue", [{"key": "ctrl+z"}, {"key": "ctrl+z ctrl+z"}]),
        acting("done", [], [{"id": "R1", "status": "verified", "evidence": "cell A1 reads KSTL"},
                            {"id": "R2", "status": "verified", "evidence": "row 3 reads Gull"},
                            {"id": WATCH_ID, "status": "verified", "evidence": "inbox has no newer file"}],
               answer="ticker and row are in"),
    ]
    p = Planner("big", "http://x/v1", style="point", client=Scripted(script))
    h = legato.Harness("small", "http://x/v1", planner=p, tools=[sh])
    h.client = Scripted([])
    env = Focusing(desktop(log))
    res = h.run("put the ticker in the sheet; the MD may change the plan, keep an eye on the inbox", env)
    assert res.done and res.refused_done == 1 and env.asked == ["Sheet"]
    assert [a.text for a in log if a.type == "type"] == ["KSTL", "KSTR"]
    assert [x["id"] for x in res.requirements] == ["R1", WATCH_ID, "R2"]
    assert all(x["status"] == "verified" for x in res.requirements) and res.requirements[0]["read"] == ["ticker"]
    assert res.answer.startswith("ticker and row are in\n\nRequirements:\nR1 verified: ticker in the sheet (evidence: cell A1")
    sent = [m["messages"][1]["content"][0]["text"] for m in p.client.sent]
    assert "Requirements (kept for you" in sent[1] and sent[1].index("Requirements") < sent[1].index("Run so far")
    assert 'typed "KSTR", close to but not R1.ticker = "KSTL"' in sent[2] and "focus: Sheet\n   -> focused Sheet" in sent[2]
    assert "done was refused" in sent[3] and "- R1 [done] ticker in the sheet" in sent[3] and "- R2 [todo] Gull row" in sent[3]
    assert "you undid done work (3 undo keys" in sent[4] and "you undid" not in sent[3]
    system = p.client.sent[0]["messages"][0]["content"]
    assert "never undo an item that is done unless a newer instruction edits or cancels it" in system
    props = p.client.sent[0]["tools"][0]["function"]["parameters"]["properties"]
    assert "requirements" in props and {"type_value", "focus"} <= set(props["actions"]["items"]["properties"])


def test_point_mode_without_requirements_is_as_before_and_the_refusals_are_capped():
    h, p = harness([act("done")], [])
    res = h.run("x", desktop([]))
    assert res.done and res.requirements == [] and res.refused_done == 0 and "Requirements (" not in json.dumps(p.client.sent)
    todo = [{"id": "R1", "text": "never verified"}]
    h, p = harness([acting("done", [], todo, answer="ok")] * (MAX_REFUSALS + 1), [])
    res = h.run("x", desktop([]))
    assert res.done and res.refused_done == MAX_REFUSALS and res.answer == "ok\n\nRequirements:\nR1 todo: never verified"


def plan(steps: list, requirements: list | None = None) -> dict:
    args = {"steps": steps, **({"requirements": requirements} if requirements is not None else {})}
    return {"content": "", "tool_calls": [{"id": "c", **call("plan", args)}], "finish_reason": "tool_calls",
            "usage": {"prompt": 10, "completion": 3}, "s": 0.01}


def test_plan_mode_keeps_requirements_types_values_gates_done_and_takes_a_new_instruction():
    ran, log = [], []
    sh = files({"cat inbox/1.txt": "Ticker is KSTL\n[exit 0]", "cat inbox/2.txt": "Also add the Gull row\n[exit 0]"}, ran)
    script = [
        plan([{"action": "shell", "command": "cat inbox/1.txt"}],
             [{"id": "R1", "text": "ticker in the sheet", "values": {"ticker": "KSTL"}, "read": ["ticker"]}]),
        plan([{"action": "focus", "text": "Sheet"}, {"action": "type_value", "ref": "R1.ticker"},
              {"action": "type", "text": "KSTR"}, {"action": "shell", "command": "cat inbox/2.txt"}],
             [{"id": "R1", "read": ["ticker"]}]),
        plan([{"action": "done"}], [{"id": "R2", "text": "Gull row", "values": {"name": "Gull"}},
                                    {"id": "R1", "status": "done"}]),
        plan([{"action": "key", "keys": "ctrl+z"}, {"action": "key", "keys": "ctrl+z"}, {"action": "key", "keys": "cmd+z"}]),
        plan([{"action": "done"}], [{"id": "R1", "status": "verified", "evidence": "A1 reads KSTL"},
                                    {"id": "R2", "status": "verified", "evidence": "row 3 reads Gull"}]),
    ]
    h = legato.Harness("m", "http://x/v1", plan=True, tools=[sh])
    h.client = Scripted(script)
    env = Focusing(desktop(log))
    res = h.run("put the ticker in the sheet", env)
    assert res.done and res.refused_done == 1 and env.asked == ["Sheet"] and ran == ["cat inbox/1.txt", "cat inbox/2.txt"]
    assert [a.text for a in log if a.type == "type"] == ["KSTL", "KSTR"]
    assert [(x["id"], x["status"]) for x in res.requirements] == [("R1", "verified"), ("R2", "verified")]
    assert res.answer.endswith("Requirements:\nR1 verified: ticker in the sheet (evidence: A1 reads KSTL)\n"
                               "R2 verified: Gull row (evidence: row 3 reads Gull)")
    sent = [json.dumps(m["messages"]) for m in h.client.sent]
    first = h.client.sent[0]
    assert "never undo an item that is done" in first["messages"][0]["content"]
    assert "marked read, but nothing read this run" in sent[1]           # R1 was marked read before the command ran
    assert "Requirements (kept for you" in sent[1]
    assert 'typed \\"KSTR\\", close to but not R1.ticker' in sent[2] and "focused Sheet" in sent[2]
    assert "done was refused" in sent[3] and "- R2 [todo] Gull row" in sent[3]
    assert "you undid done work (3 undo keys" in sent[4]
    step = first["tools"][0]["function"]["parameters"]
    assert "requirements" in step["properties"]
    assert {"type_value", "focus"} <= set(step["properties"]["steps"]["items"]["properties"]["action"]["enum"])


def test_the_plan_tool_offers_type_value_and_focus_before_done_and_the_mac_prompt_still_splices():
    enum = plans.plan_tool(5)["function"]["parameters"]["properties"]["steps"]["items"]["properties"]["action"]["enum"]
    assert enum[-4:] == ["type_value", "focus", "done", "fail"]
    from legato import app_engine
    system = app_engine._app_plan_system()
    assert "type_value (ref" in system and "focus (text" in system


def test_a_failed_focus_stops_the_batch_and_a_rollout_is_not_offered_focus():
    from legato.loop.point import FOCUS_LINE, Pointing
    h, p = harness([acting("continue", [{"focus": "Sheet"}, {"type": "KSTL"}]), act("done")], [])
    log = []
    res = h.run("x", desktop(log))                # the base desktop cannot focus: KSTL is not typed elsewhere
    assert res.done and not [a for a in log if a.type == "type"]
    assert "The last batch stopped: focus_window is not available" in p.client.sent[1]["messages"][1]["content"][0]["text"]
    h, p = harness([acting("continue", [{"focus": "Sheet"}, {"key": "ctrl+s"}]), act("done")], [])
    s = Pointing(h, "x", desktop([]).observe().screenshot, focus=False)
    assert s.next(desktop([]).observe().screenshot) == [] and s.status == "done"
    assert "focus is not available here" in p.client.sent[1]["messages"][1]["content"][0]["text"]
    assert FOCUS_LINE not in p.client.sent[0]["messages"][0]["content"]


def test_plain_text_endings_do_not_pass_the_done_gate():
    todo = [{"id": "R1", "text": "never verified"}]
    h = legato.Harness("m", "http://x/v1", plan=True, end_fix=True)
    h.client = Scripted([plan([{"action": "key", "keys": "ctrl+s"}], todo)] +
                        [{"content": "All finished.", "tool_calls": None, "finish_reason": "stop",
                          "usage": {"prompt": 1, "completion": 1}, "s": 0.01}] * 8)
    res = h.run("x", desktop([]), max_steps=9)
    assert res.done and res.refused_done == MAX_REFUSALS and "R1 todo: never verified" in res.answer


def test_requirements_of_a_plan_written_as_a_wrapped_call_in_text():
    from legato.loop.plan import plan_requirements
    text = '{"name": "plan", "arguments": {"steps": [], "requirements": [{"id": "R1", "text": "x"}]}}'
    assert plan_requirements({"content": text}) == [{"id": "R1", "text": "x"}]
    flat = '{"steps": [{"action": "done"}], "requirements": [{"id": "R2", "text": "y"}], "arguments": {"z": 1}}'
    assert plan_requirements({"content": flat}) == [{"id": "R2", "text": "y"}]

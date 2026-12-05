"""Long-task time: shell timeouts that say not to retry, the bounce detector, RunResult.stats."""
from __future__ import annotations

import json
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import legato  # noqa: E402
from legato.actions import Action  # noqa: E402
from legato.loop.bounce import SWITCH_NOTE, Bounce, kind, undos  # noqa: E402
from legato.loop.harness import REPEAT_TIMEOUT, RunResult  # noqa: E402
from legato.rl.fake import tiny_png  # noqa: E402
from legato.tools import TIMED_OUT, ToolCall, bash, timed_out  # noqa: E402
from test_point import Scripted, act, harness  # noqa: E402


class Shell:
    """A desktop shell that times out on "sleep" and records each timeout it was given."""
    def __init__(self):
        self.ran: list = []

    def shell(self, cmd: str, timeout_s: float) -> str:
        self.ran.append((cmd, timeout_s))
        return f"[exit timeout after {timeout_s:g} s]" if "sleep" in cmd else "ok\n[exit 0]"


def screens(n: int = 2):
    pngs = []
    for i in range(n):
        p = tiny_png(i + 1, w=8, h=8)
        pngs.append(p[:16] + struct.pack(">II", 1000, 500) + p[24:])
    return pngs


def test_planner_shell_defaults_to_15_s_and_a_call_may_ask_for_up_to_300():
    from legato.agent import guarded_shell
    sh = Shell()
    tool = guarded_shell(sh, None)
    assert "timeout_s" in tool.parameters["properties"]
    tool.handler({"command": "ls"})
    tool.handler({"command": "make", "timeout_s": 120})
    tool.handler({"command": "make", "timeout_s": 9000})
    assert [t for _c, t in sh.ran] == [15.0, 120.0, 300.0]
    assert "timeout_s" not in bash(sh).parameters["properties"]       # a plain bash tool keeps its fixed timeout


def test_a_timeout_says_not_to_retry_and_keeps_the_exit_line_last():
    out = bash(Shell(), timeout_s=15).handler({"command": "sleep 99"})
    assert TIMED_OUT.format(s=15) in out and out.endswith("[exit timeout after 15 s]") and timed_out(out)
    assert "do not retry this command; use the screen or a different command" in out
    assert not timed_out("ok\n[exit 0]")


def test_app_engine_shell_and_applescript_timeouts_say_the_same(monkeypatch):
    from legato import app_engine, tools
    monkeypatch.setattr(app_engine.mac_tools, "local_shell", lambda cmd, t: f"[exit timeout after {t:g} s]")
    assert TIMED_OUT.format(s=30) in app_engine.shell_tool(lambda q: True).handler({"command": "sleep 99"})

    class Mac:
        def shell(self, cmd, t):
            return f"[exit timeout after {t:g} s]" if cmd.startswith("osascript") else "[exit 0]"
    out = tools.applescript(Mac(), timeout_s=30).handler({"script": 'tell application "Finder" to get name'})
    assert out.startswith("compiled, then failed when it ran") and TIMED_OUT.format(s=30) in out
    from legato.loop.plan import tool_failed
    assert tool_failed(out)


def test_the_same_command_timing_out_twice_is_refused_and_counted():
    sh = Shell()
    h = legato.Harness("m", "http://x/v1", tools=[bash(sh, timeout_s=15)])
    h._stats = RunResult("t").stats
    for _ in range(3):
        out = h.call_tool(ToolCall("bash", {"command": "sleep 99"}))
    assert out == REPEAT_TIMEOUT and len(sh.ran) == 2 and h._stats["shell_timeouts"] == 2
    assert "ok" in h.call_tool(ToolCall("bash", {"command": "ls"}))      # a different command still runs


def test_bounce_needs_four_switch_only_batches_and_a_cycle():
    tab, click = Action("key", keys="alt+Tab"), Action("click", x=1, y=1)
    b = Bounce()
    assert [b.batch([tab], [d], 2.0) for d in "ABA"] == [None, None, None]
    assert b.batch([click], ["B"], 3.0) == SWITCH_NOTE and b.switch_only_s == 9.0
    assert b.batch([tab], ["A"], 1.0) == SWITCH_NOTE and b.switch_only_s == 10.0    # each batch counted once
    b = Bounce()
    assert [b.batch([tab], [d], 1.0) for d in "ABCD"] == [None] * 4                  # new screens each time: no cycle
    b = Bounce()
    for d in "ABA":
        b.batch([tab], [d], 1.0)
    assert b.batch([Action("type", text="x")], ["B"], 1.0) is None and b.switch_only_s == 0     # it typed
    assert b.batch([ToolCall("bash", {"command": "ls"})], ["A"], 1.0) is None                  # it ran a command
    assert kind(Action("key", keys="ctrl+s")) == "act" and kind(Action("key", keys="cmd+`")) == "switch"


def test_undo_bursts_count_batches_with_three_undo_keys():
    z = [Action("key", keys="ctrl+z"), Action("key", keys="cmd+z ctrl+z")]
    assert undos(z) == 3 and undos([Action("key", keys="ctrl+z ctrl+z")]) == 2
    b = Bounce()
    b.batch(z, ["A"], 1.0)
    b.batch(z[:1], ["A"], 1.0)
    assert b.undo_bursts == 1


def test_point_loop_warns_the_planner_and_fills_stats():
    tab = {"key": "alt+Tab"}
    h, p = harness([act("continue", tab)] * 4 + [act("continue", {"shell": "sleep 99"}),
                   act("continue", {"key": "ctrl+z ctrl+z ctrl+z"}), act("done")], [])
    h.tools = {"bash": bash(Shell(), timeout_s=15)}
    a, b = screens()
    shots = iter([a] + [b, a] * 10)
    log = []
    res = h.run("t", legato.attach(screenshot=lambda: next(shots), execute=lambda x: log.append(x), fixed_wait_s=0))
    texts = [m["messages"][1]["content"][0]["text"] for m in p.client.sent]
    assert [SWITCH_NOTE in t for t in texts] == [False] * 4 + [True, False, False]
    assert res.stats["shell_timeouts"] == 1 and res.stats["undo_bursts"] == 1 and res.stats["switch_only_s"] >= 0
    assert "1 shell timeout" in res.report() and "1 undo burst" in res.report()


def test_report_says_the_stats_in_one_line_and_nothing_when_there_are_none():
    r = RunResult("t", status="done", done=True, wall_s=10.0)
    assert r.report().count("\n") == 1
    r.stats.update(switch_only_s=41.5, shell_timeouts=2, per_app_s={"Mail": 3.0, "Notes": 7.0})
    assert r.report().splitlines()[-1] == ("41.5 s switching windows without acting; 2 shell timeouts; "
                                           "by app: Notes 7.0 s, Mail 3.0 s.")


def test_plan_loop_warns_the_model_and_fills_stats():
    sent = []
    plan = {"steps": [{"action": "key", "keys": "alt+Tab"}]}

    def chat(msgs, **k):
        sent.append(msgs)
        args = plan if len(sent) <= 4 else {"steps": [{"action": "done"}]}
        return {"content": "", "tool_calls": [{"type": "function", "function": {
            "name": "plan", "arguments": json.dumps(args)}}], "usage": {"prompt": 1}, "s": 0.01}
    h = legato.Harness("m", "http://x/v1", plan=True, coords="pixels", model_size=None)
    h.client.chat = chat
    a, b = screens()
    shots = iter([a] + [b, a] * 20)
    res = h.run("t", legato.attach(screenshot=lambda: next(shots), execute=lambda x: None, fixed_wait_s=0))
    assert res.done and res.stats["switch_only_s"] >= 0 and set(res.stats) == {
        "switch_only_s", "shell_timeouts", "per_app_s", "undo_bursts"}
    assert SWITCH_NOTE in json.dumps(sent[4]) and SWITCH_NOTE not in json.dumps(sent[3])


def test_a_timed_out_step_is_a_failed_check():
    from legato.loop.plan import tool_failed
    assert tool_failed("partial\n" + TIMED_OUT.format(s=15) + "\n[exit timeout after 15 s]")
    assert tool_failed("[exit 124]") and not tool_failed("ok\n[exit 0]")

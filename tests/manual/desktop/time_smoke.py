"""The real loop on a real X screen (run by the `native` job in ci.yml under xvfb-run): a scripted planner and
pointer, a shell command that times out, and clicks that bounce between two spots with nothing typed.

xeyes follows the pointer, so clicking left, right, left, right gives the screens A, B, A, B: the bounce detector
should tell the planner, and RunResult.stats should count the switching time and the one shell timeout.
"""
import json
import subprocess
import time

import legato
from legato.agent import guarded_shell
from legato.loop.bounce import SWITCH_NOTE
from legato.loop.delegate import Planner


def rec(name: str, args: dict) -> dict:
    return {"content": "", "finish_reason": "tool_calls", "s": 0.01, "usage": {"prompt": 1, "completion": 1},
            "tool_calls": [{"type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}


class Scripted:
    def __init__(self, script: list):
        self.script, self.sent = list(script), []

    def chat(self, messages, **kw) -> dict:
        self.sent.append(messages)
        return self.script.pop(0)


eyes = subprocess.Popen(["xeyes", "-geometry", "400x300+0+0"])
time.sleep(2)
try:
    env = legato.local(confirm=None)
    click = {"click": "the eyes"}
    planner = Scripted([rec("act", {"status": "continue", "actions": [{"shell": "sleep 30", "timeout_s": 2}]})] +
                       [rec("act", {"status": "continue", "actions": [click]})] * 4 +
                       [rec("act", {"status": "done", "answer": "ok"})])
    pointer = Scripted([rec("point", {"found": True, "coordinate": [x, 150]})
                        for x in (40, 360, 40, 360)])
    p = Planner("planner", "http://x/v1", client=planner, style="point")
    hns = legato.Harness("pointer", "http://x/v1", planner=p, coords="pixels", model_size=None,
                         tools=[guarded_shell(None, None)])
    hns.client = pointer
    res = hns.run("look at the eyes", env, max_steps=20)
    print(res.report())
    print("stats", res.stats)
    asked = [m[1]["content"][0]["text"] for m in planner.sent]
    assert res.done, res.error
    assert res.stats["shell_timeouts"] == 1, res.stats
    assert "do not retry this command" in asked[1]
    assert SWITCH_NOTE in asked[5] and res.stats["switch_only_s"] > 0, (asked[-1], res.stats)
    assert isinstance(res.stats["per_app_s"], dict)
    env.close()
finally:
    eyes.kill()
print("time smoke passed")

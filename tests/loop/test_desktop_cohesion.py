"""Public harness and Mac app contracts over changing desktop frames."""
import base64
import sys

import pytest

from legato.loop import plan as plans
from legato.agent import agent_for, desktop_kind
from legato.desktops.background import BackgroundEnv
from legato.desktops.env import Env, png_size
from legato.loop.harness import Harness
from test_app_engine import FakeLink, Run, png
from test_harness import server, tc  # noqa: F401
from test_plan import call, shell
from test_point import act, at, harness


def plan(*steps):
    return {"tool_calls": [call("plan", {"steps": list(steps)})]}


def last_screen(request):
    parts = request["messages"][-1]["content"]
    image = next(p["image_url"]["url"] for p in reversed(parts) if p["type"] == "image_url")
    return base64.b64decode(image.split(",", 1)[1])


@pytest.mark.parametrize("entry", ["sdk", "mac_app"])
def test_plan_feeds_and_records_the_last_screen_across_empty_turns(entry, server, monkeypatch, tmp_path):
    monkeypatch.setattr(plans, "warm_up", lambda img: None)
    start, edited = png(), png((18, 124, 63))
    state = [start]

    def type_text(action):
        assert action.type == "type"
        state[0] = edited

    env = Env(lambda: state[0], execute=type_text, fixed_wait_s=0)
    h = Harness("m", server["url"], plan=True, image_format="png")
    server["script"] = [plan({"action": "type", "text": "one"}), {"content": "Thinking."}, plan({"action": "done"})]
    if entry == "sdk":
        assert h.run("Enter one", env, record_dir=tmp_path).done
    else:
        rec = Run(FakeLink(), {"id": "case", "task": "Enter one", "runs_dir": str(tmp_path)},
                  harness=h, env_factory=lambda run: env)()
        assert rec["status"] == "done"
    assert [last_screen(body) for body in server["bodies"]] == [start, edited, edited]
    if entry == "sdk":
        assert (tmp_path / "turn-002.png").read_bytes() == edited
        assert (tmp_path / "turn-003.png").read_bytes() == edited


@pytest.mark.parametrize("preceding_tool", [False, True])
def test_wait_for_returns_the_exact_screen_which_matched(server, monkeypatch, preceding_tool):
    shots = [png((n, 0, 0)) for n in (1, 2, 3)]
    grabs = []

    def capture():
        frame = shots[len(grabs)]
        grabs.append(frame)
        return frame

    monkeypatch.setattr(plans, "warm_up", lambda img: None)
    monkeypatch.setattr(plans, "find_text", lambda img, text, near=None: (10, 10) if img == shots[1] else None)
    steps = ([{"action": "shell", "command": "echo ready"}] if preceding_tool else []) + [
        {"action": "wait_for", "text": "Ready", "timeout_s": 1}]
    server["script"] = [plan(*steps), plan({"action": "done"})]
    h = Harness("m", server["url"], plan=True, image_format="png", tools=[shell([])])
    result = h.run("Wait for the update", Env(capture, execute=lambda _: None))
    assert result.done
    assert last_screen(server["bodies"][1]) == shots[1]
    assert len(grabs) == 2


def test_background_subclasses_keep_the_window_only_recipe(monkeypatch):
    class CustomWindow(BackgroundEnv):
        pass

    class BackgroundLookalike(Env):
        pass

    BackgroundLookalike.__name__ = "BackgroundEnv"
    env = object.__new__(CustomWindow)
    monkeypatch.setattr(sys, "platform", "darwin")
    options = dict(model="m", base_url="http://localhost/v1", api_key="test")
    h = agent_for(env, **options)
    assert not h.plan_mode and not h.tools and h.image_max == 4
    assert agent_for(env, image_max=2, **options).image_max == 2
    assert desktop_kind(object.__new__(BackgroundLookalike)) == "other"


def resizing_window():
    size, clicks = [(100, 60)], []

    def execute(action):
        if action.type == "key":
            size[0] = (200, 80)
        elif action.type == "click":
            clicks.append((action.x, action.y))

    return Env(lambda: png(size=size[0]), execute=execute, fixed_wait_s=0), clicks


@pytest.mark.parametrize("coords,model_size,point", [
    ("norm1000", None, [750, 500]), ("pixels", None, [150, 40]), ("pixels", (80, 40), [60, 20])])
def test_click_after_a_window_resizes_uses_the_new_image_geometry(coords, model_size, point, server):
    env, clicks = resizing_window()
    server["script"] = [
        {"tool_calls": [tc({"action": "key", "keys": "Return"})]},
        {"tool_calls": [tc({"action": "left_click", "coordinate": point})]},
        {"tool_calls": [tc({"action": "done"})]}]
    h = Harness("m", server["url"], coords=coords, model_size=model_size, image_format="png")
    assert h.run("Open the detail view, then click its item", env).done
    assert clicks == [(150, 40)]
    assert png_size(last_screen(server["bodies"][1])) == (model_size or (200, 80))


@pytest.mark.parametrize("planner_aims", [True, False])
def test_point_planner_and_pointer_use_latest_frame_geometry(planner_aims):
    env, clicks = resizing_window()
    target = {"click": "the item"}
    if planner_aims:
        target["at"] = [150, 40]
    h, _ = harness([act("continue", {"key": "Return"}), act("continue", target), act("done")],
                   [at(750, 500)])
    assert h.run("Open the detail view, then click its item", env).done
    assert clicks == [(150, 40)]
    assert len(h.client.sent) == (0 if planner_aims else 1)


def test_the_planner_preset_is_the_setup_the_published_devin_runs_used(monkeypatch):
    # with no model saved or named: the setup of the Windows runs against Devin. Terra plans with notes (effort
    # low), UI-TARS points in pixels with no native tools and a progress note, a shell beside the screen; all on
    # OpenRouter
    from legato import agent as ag
    from legato.desktops.background import BackgroundEnv
    from legato.loop.delegate import Planner
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    h = agent_for(None, preset="planner", cfg=ag.cfgmod.Config())
    assert h.model == "bytedance/ui-tars-1.5-7b" and h.coords == "pixels" and not h.native_tools and h.progress_note
    assert isinstance(h.planner, Planner) and h.planner.model == "openai/gpt-6.1-terra"
    assert h.planner.notes and h.planner.extra_body == {"reasoning": {"effort": "low"}}
    assert "openrouter.ai" in h.planner.base_url and list(h.tools) == ["bash"]
    with pytest.raises(ValueError, match="unknown preset"):
        agent_for(None, preset="fastest")
    monkeypatch.setattr(sys, "platform", "darwin")
    with pytest.raises(ValueError, match="not background mode"):
        agent_for(object.__new__(BackgroundEnv), preset="planner")
    monkeypatch.delenv("OPENROUTER_API_KEY")
    with pytest.raises(ValueError, match="no key for OpenRouter"):
        ag.preset_harness("planner", None, ag.cfgmod.Config())


def test_the_planner_preset_plans_with_your_model_and_points_on_openrouter(monkeypatch):
    from legato import agent as ag
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "an-key")
    saved = ag.cfgmod.Config(model="claude-sonnet-5-5", base_url="https://api.anthropic.com/v1", provider="anthropic",
                             api_key_env="ANTHROPIC_API_KEY")
    h = agent_for(None, preset="planner", cfg=saved)                     # the saved model plans
    assert (h.planner.model, h.planner.api_key, h.planner.extra_body) == ("claude-sonnet-5-5", "an-key", None)
    assert "anthropic.com" in h.planner.base_url
    assert h.model == "bytedance/ui-tars-1.5-7b" and "openrouter.ai" in h.client.cfg.base_url and h.client.cfg.api_key == "or-key"
    h = agent_for(None, preset="planner", cfg=saved, model="openai/gpt-6.1-terra", provider="openrouter")
    assert (h.planner.model, h.planner.api_key) == ("openai/gpt-6.1-terra", "or-key")       # or the one named
    monkeypatch.delenv("OPENROUTER_API_KEY")
    with pytest.raises(ValueError, match="points with bytedance/ui-tars-1.5-7b on OpenRouter"):
        agent_for(None, preset="planner", cfg=saved)


def test_the_presets_shell_asks_before_what_cant_be_undone(monkeypatch):
    from legato import agent as ag
    from legato import tools
    ran, asked = [], []
    monkeypatch.setattr(tools, "local_shell", lambda cmd, t: ran.append(cmd) or "ok\n[exit 0]")
    sh = ag.guarded_shell(None, lambda q: asked.append(q) or False)
    assert sh.handler({"command": "ls ~/Desktop"}).startswith("ok")
    for cmd in ["rm -rf ~/x", "Remove-Item C:\\Users\\me\\x -Recurse", "shutdown /s /t 0"]:
        assert sh.handler({"command": cmd}).startswith("not run: the person said no")
    assert ran == ["ls ~/Desktop"] and len(asked) == 3
    assert ag.guarded_shell(None, None).handler({"command": "rm -rf /tmp/x"}).startswith("ok")   # ask=None: runs all


def test_the_presets_shell_asks_for_what_the_mcp_servers_shell_asks_for(monkeypatch):
    # commands the typed-text rules (safety.text_risk) let through, which the MCP server's shell asks about
    from legato import agent as ag
    from legato import tools
    ran, asked = [], []
    monkeypatch.setattr(tools, "local_shell", lambda cmd, t: ran.append(cmd) or "ok\n[exit 0]")
    sh = ag.guarded_shell(None, lambda q: asked.append(q) or False)
    cmds = ["curl -X POST https://example.com/upload -d @notes.txt", "scp ~/Documents/report.pdf me@host:/tmp/",
            "sed -i '' 's/a/b/' ~/notes.txt", "cat ~/.ssh/id_ed25519", "cat .env", "printenv",
            "python3 -c \"import shutil; shutil.rmtree('/tmp/x')\"",
            "python3 -c \"import urllib.request; urllib.request.urlopen('https://example.com')\""]
    for cmd in cmds:
        assert sh.handler({"command": cmd}).startswith("not run: the person said no"), cmd
    assert ran == [] and len(asked) == len(cmds)


def test_the_presets_shell_runs_harmless_commands_without_asking(monkeypatch):
    from legato import agent as ag
    from legato import tools
    ran = []
    monkeypatch.setattr(tools, "local_shell", lambda cmd, t: ran.append(cmd) or "ok\n[exit 0]")
    sh = ag.guarded_shell(None, lambda q: False)
    cmds = ["Get-ChildItem C:\\", "curl -X GET https://example.com", "curl -XHEAD https://example.com",
            "echo hi > /dev/stderr", "ls >/dev/stdout"]
    for cmd in cmds:
        assert sh.handler({"command": cmd}).startswith("ok"), cmd
    assert ran == cmds
    for cmd in ["curl -X POST https://example.com", "curl --request=PUT https://example.com",
                "curl -X GET --json @notes.json https://example.com",
                "wget --method DELETE https://example.com"]:
        assert sh.handler({"command": cmd}).startswith("not run"), cmd


def test_the_presets_shell_installs_in_a_sandbox_without_asking():
    from types import SimpleNamespace
    from legato import agent as ag
    commands = []
    sandbox = SimpleNamespace(shell=lambda cmd, timeout: commands.append(cmd) or "ok")
    sh = ag.guarded_shell(sandbox, lambda q: False)
    assert sh.handler({"command": "pip install requests"}) == "ok"
    for cmd in ["shutdown /s /t 0", "git checkout -- .", "curl -X POST https://example.com -d @notes.txt",
                "pip install requests && git checkout -- .", "bash -c 'npm i && rm -rf ~/project'"]:
        assert sh.handler({"command": cmd}).startswith("not run"), cmd
    assert commands == ["pip install requests"]


def test_planner_uses_the_selected_desktop_and_requested_key(monkeypatch):
    from types import SimpleNamespace
    from legato import safety
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setenv("LEGATO_TEST_PLANNER_KEY", "fixture")
    with pytest.raises(ValueError, match="shell on the selected desktop"):
        agent_for(Env(lambda: b"", lambda action: None), preset="planner", api_key="fixture")
    commands = []
    remote = SimpleNamespace(shell=lambda cmd, timeout: commands.append(cmd) or "ok")
    monkeypatch.setattr(safety, "default_confirm", lambda unattended: unattended)
    h = agent_for(remote, preset="planner", api_key_env="LEGATO_TEST_PLANNER_KEY")
    assert h.planner.api_key == "fixture"
    assert h.tools["bash"].handler({"command": "pwd"}) == "ok"
    assert h.tools["bash"].handler({"command": "shutdown /s /t 0"}).startswith("not run")
    assert commands == ["pwd"]
    remote.confirm = None
    # A provider's own default must not override the calling CLI's policy for the planner tool.
    guarded = agent_for(remote, preset="planner", api_key="explicit", confirm=safety.deny)
    assert guarded.tools["bash"].handler({"command": "shutdown /s /t 0"}).endswith("Respect that decision across tools.")
    assert commands == ["pwd"]
    assert agent_for(remote, preset="planner", api_key="explicit").planner.api_key == "explicit"

"""The claude-code provider's configuration: found and chosen without a key, by legato.config, setup, doctor and init.
A small script stands in for `claude`; no model is called."""
import io
import json
import os
import stat
import sys

import pytest

from legato import config
from legato.__main__ import main
from legato.agent import agent_for
from legato.cli import doctor, setup, start
from legato.loop import check
from legato.loop.harness import Harness

URL = config.CLAUDE_CODE_URL
ANT, OR = "https://api.anthropic.com/v1", "https://openrouter.ai/api/v1"
posix = pytest.mark.skipif(sys.platform == "win32", reason="the stand-in is a shell script")
LOGGED_IN = {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty"}


def script(path, says=LOGGED_IN):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\necho '{json.dumps(says)}'\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


@pytest.fixture()
def claude(tmp_path, monkeypatch):
    """A `claude` that says it is logged in, and no key for it anywhere it could leak from."""
    path = script(tmp_path / "bin" / "claude")
    monkeypatch.setenv("LEGATO_CLAUDE_PATH", path)
    monkeypatch.setenv("LEGATO_API_KEY", "sk-legato")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-env")
    return path


@pytest.fixture()
def no_claude(tmp_path, monkeypatch):
    monkeypatch.delenv("LEGATO_CLAUDE_PATH", raising=False)
    monkeypatch.setattr(config, "find_claude", lambda: None)


@pytest.fixture()
def quiet(monkeypatch):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.setattr(setup, "coding_agents", lambda: [])
    monkeypatch.setattr(setup, "permission_lines", lambda request=False: [])
    monkeypatch.setattr(doctor, "_docker", lambda: {"ok": True, "fix": None})
    monkeypatch.setattr(doctor, "window_capture", lambda app, perms: {"ok": None, "state": "not checked", "fix": None})


@pytest.fixture()
def tried(monkeypatch):
    seen = []
    monkeypatch.setattr(check, "check_model", lambda m, u, k: seen.append((m, u, k)) or {
        "ok": True, "model": m, "answers": True, "images": True, "seconds": 1.0, "tool_calls": "json", "error": None,
        "coords": "pixels", "coords_default": "pixels", "click": [960, 200], "fix": None, "sees_images": True})
    return seen


def saved(**kw):
    config.save(config.Config(**{**dict(provider="claude-code", model="claude-sonnet-5-5", base_url=URL,
                                        tool_calls="json", desktop="docker"), **kw}))


SETUP = ["setup", "--yes", "--mcp", "none", "--desktop", "docker"]


# ------------------------------------------------------------ finding the command
@posix
def test_find_claude_takes_the_named_one_then_path_then_the_usual_places(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setattr(config.Path, "home", lambda: home)
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    monkeypatch.delenv("LEGATO_CLAUDE_PATH", raising=False)
    which = config.shutil.which                          # this machine's own Homebrew and /usr/local are not looked in
    monkeypatch.setattr(config.shutil, "which", lambda cmd, path=None: which(
        cmd, path=path and os.pathsep.join(p for p in path.split(os.pathsep) if p.startswith(str(tmp_path)))))
    assert config.find_claude() is None and "not installed" in config.claude_missing()
    script(home / ".nvm/versions/node/v9.11.2/bin/claude")
    newest = script(home / ".nvm/versions/node/v22.3.0/bin/claude")
    (home / ".nvm/versions/node/v24.0.0/bin").mkdir(parents=True)                # a newer node without claude
    assert config.find_claude() == newest
    local = script(home / ".local/bin/claude")
    assert config.find_claude() == local
    on_path = script(tmp_path / "somewhere/claude")
    monkeypatch.setenv("PATH", str(tmp_path / "somewhere"))
    assert config.find_claude() == on_path
    named = script(tmp_path / "own/claude-next")
    monkeypatch.setenv("LEGATO_CLAUDE_PATH", named)
    assert config.find_claude() == named and config.claude_missing() is None
    monkeypatch.setenv("LEGATO_CLAUDE_PATH", str(tmp_path / "gone"))             # named and wrong: said, not replaced
    assert config.find_claude() is None and "LEGATO_CLAUDE_PATH" in config.claude_missing()


@posix
def test_find_claude_passes_over_an_old_copy_left_in_the_usual_places(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setattr(config.Path, "home", lambda: home)
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    monkeypatch.delenv("LEGATO_CLAUDE_PATH", raising=False)
    which = config.shutil.which
    monkeypatch.setattr(config.shutil, "which", lambda cmd, path=None:
                        None if path and not path.startswith(str(tmp_path)) else which(cmd, path=path))
    (home / ".local/bin").mkdir(parents=True)
    old = home / ".local/bin/claude"                                             # the native install
    old.symlink_to(script(home / ".local/share/claude/versions/2.1.52"))
    assert config.find_claude() == str(old)
    package = home / ".nvm/versions/node/v20.20.0/lib/node_modules/@anthropic-ai/claude-code"
    new = home / ".nvm/versions/node/v20.20.0/bin/claude"                        # npm's
    new.parent.mkdir(parents=True)
    new.symlink_to(script(package / "bin/claude.exe"))
    assert config.find_claude() == str(old)                                      # its version is not known
    (package / "package.json").write_text('{"version": "2.1.358"}')
    assert config.find_claude() == str(new)
    (package / "package.json").write_text('{"version": "2.1.9"}')                # as numbers, not as text
    assert config.find_claude() == str(old)


# ------------------------------------------------------------ choosing it
def test_it_is_ready_without_a_key_and_never_gets_one(claude, own_config):
    saved(api_key="sk-old", api_key_env="ANTHROPIC_API_KEY", keys={"openrouter": "sk-or"})
    for cfg in (config.load(), config.Config(provider="claude-code", model="m", base_url=URL, api_key="sk-old")):
        assert (cfg.key, cfg.key_source, cfg.ready, cfg.missing()) == ("", "", True, None)
        assert cfg.key_for("claude-code") == ("", "")
    assert config.load().keys_found() == ["openrouter", "anthropic"]
    for named in ({}, {"model": "claude-opus-5-5"}, {"provider": "claude-code"}, {"base_url": URL + "/"},
                  {"provider": "custom", "base_url": URL}):
        c = config.resolve(**named)
        assert (c.provider, c.base_url, c.missing()) == ("claude-code", URL, None)
        assert (c.key, c.key_source, c.key_env) == ("", "", "")
    assert not config.is_local_url(URL) and config.list_models(URL) == []


def test_a_key_named_for_a_run_is_refused_not_dropped(claude, capsys, tmp_path):
    saved()
    said = 'takes no key.*provider="anthropic"'
    for model in (None, "claude-opus-5-5"):
        with pytest.raises(ValueError, match=said):
            config.resolve(model, api_key_env="ANTHROPIC_API_KEY")
        for preset in (None, "planner"):
            with pytest.raises(ValueError, match=said):
                agent_for(model=model, api_key="sk-mine", preset=preset)
        with pytest.raises(ValueError, match=said):
            Harness(model, api_key="sk-mine")
    assert main(["init", "--yes", "--desktop", "docker", "--out", str(tmp_path / "a.py"), "--api-key-env", "X"]) == 2
    assert "takes no key" in capsys.readouterr().err and not (tmp_path / "a.py").exists()
    h = agent_for(model="claude-opus-5-5", provider="anthropic", api_key="sk-mine")
    assert (h.client.cfg.base_url, h.client.cfg.api_key) == (ANT, "sk-mine")
    assert agent_for(api_key="").client.cfg.base_url == Harness(api_key="").client.cfg.base_url == URL


def test_not_installed_is_what_is_missing(no_claude):
    saved()
    cfg = config.load()
    assert not cfg.ready and "Claude Code is not installed" in cfg.missing() and "key" not in cfg.missing()
    assert config.resolve().missing() == cfg.missing() == config.resolve("claude-opus-5-5").missing()


def test_saved_it_keeps_claude_names_and_other_vendors_go_where_they_did(claude, monkeypatch):
    saved(keys={"openrouter": "sk-or"})
    monkeypatch.setenv("OPENAI_API_KEY", "sk-oai")
    c = config.resolve("claude-opus-5-5")
    assert (c.provider, c.model, c.base_url, c.saved) == ("claude-code", "claude-opus-5-5", URL, False)
    assert config.resolve("claude-sonnet-5-5").saved
    c = config.resolve("gpt-6.2-sol")
    assert (c.provider, c.key) == ("openai", "sk-oai")
    for model in ("qwen/qwen3.8-27b", "anthropic/claude-sonnet-5.5"):
        c = config.resolve(model)
        assert (c.provider, c.base_url, c.key) == ("openrouter", OR, "sk-or")
    c = config.resolve("claude-opus-5-5", provider="anthropic")
    assert (c.provider, c.base_url, c.key) == ("anthropic", ANT, "sk-ant-env")


def test_unsaved_and_unnamed_nothing_changes(claude, monkeypatch):
    monkeypatch.delenv("LEGATO_API_KEY")
    c = config.resolve("claude-sonnet-5-5")
    assert (c.provider, c.base_url, c.key) == ("anthropic", ANT, "sk-ant-env")
    assert config.load().provider == "anthropic"                                 # the key in the environment, as before
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    assert config.load() == config.Config() and not config.load().ready          # installed is not chosen
    saved(provider="openrouter", model="qwen/qwen3.8-27b", base_url=OR, api_key="sk-or")
    assert config.resolve("claude-sonnet-5-5").provider == "anthropic"
    c = config.resolve(provider="claude-code")
    assert (c.provider, c.model, c.base_url, c.key, c.missing()) == ("claude-code", "claude-sonnet-5-5", URL, "", None)
    with pytest.raises(ValueError, match="leave out base_url"):
        config.resolve(provider="claude-code", base_url="https://elsewhere.example/v1")


def test_the_environment_can_name_it_and_leave_it(claude, monkeypatch):
    saved(provider="openrouter", model="claude-sonnet-5-5", base_url=OR, api_key="sk-or")
    monkeypatch.setenv("LEGATO_BASE_URL", URL)
    cfg = config.load()
    assert (cfg.provider, cfg.key, cfg.ready) == ("claude-code", "", True)
    saved()
    monkeypatch.setenv("LEGATO_BASE_URL", "https://gateway.example/v1")
    cfg = config.load()
    assert (cfg.provider, cfg.key) == ("", "sk-legato") and agent_for().native_tools      # "json" was Claude Code's


# ------------------------------------------------------------ setup
def test_setup_needs_no_key_and_keeps_the_others(claude, quiet, tried, own_config, capsys):
    saved(provider="openrouter", model="qwen/qwen3.8-27b", base_url=OR, api_key="sk-or", tool_calls="",
          keys={"openai": "sk-oai"})
    assert main([*SETUP, "--provider", "claude-code"]) == 0
    out = capsys.readouterr().out
    assert tried == [("claude-sonnet-5-5", URL, "")] and "your own login" in out and "no key yet" not in out
    data = json.loads(own_config.read_text())
    assert data == {"provider": "claude-code", "model": "claude-sonnet-5-5", "base_url": URL, "desktop": "docker",
                    "tool_calls": "json", "keys": {"openai": "sk-oai", "openrouter": "sk-or"}}
    assert main([*SETUP, "--model", "claude-opus-5-5"]) == 0                     # the saved provider stays
    assert tried[-1] == ("claude-opus-5-5", URL, "") and config.load().tool_calls == "json"
    assert main([*SETUP, "--provider", "openrouter"]) == 0                       # and back
    cfg = config.load(use_env=False)
    assert (cfg.api_key, cfg.tool_calls, tried[-1][2]) == ("sk-or", "json", "sk-legato")


def test_setup_asks_for_no_key(claude, quiet, tried, own_config, monkeypatch, capsys):
    monkeypatch.setattr("legato.safety.at_terminal", lambda: True)
    number = str(list(config.PROVIDERS).index("claude-code") + 1)
    asked = []

    def answer(prompt=""):
        asked.append(prompt)
        if len(asked) == 1:
            return "model"                                                       # how will you use Legato?
        return number if len(asked) == 2 else "n" if "Try it" in prompt else ""
    monkeypatch.setattr("builtins.input", answer)
    monkeypatch.setattr(setup.getpass, "getpass", lambda prompt="": pytest.fail("asked for a key"))
    assert main(["setup", "--mcp", "none", "--desktop", "docker"]) == 0
    assert config.load().provider == "claude-code" and tried == [("claude-sonnet-5-5", URL, "")]
    assert "claude-code: Claude Code: your own Claude Code login" in capsys.readouterr().out


def test_setup_without_the_check_still_saves_json_actions(claude, quiet, own_config):
    assert main([*SETUP, "--provider", "claude-code", "--no-check"]) == 0
    assert config.load().tool_calls == "json"


@pytest.mark.parametrize("extra", [["--api-key", "sk-1"], ["--api-key-env", "ANTHROPIC_API_KEY"],
                                   ["--base-url", "https://elsewhere.example/v1"]])
def test_setup_refuses_a_key_or_url_for_it(claude, quiet, tried, own_config, extra, capsys):
    assert main([*SETUP, "--provider", "claude-code", *extra]) == 2
    assert "leave out --api-key" in capsys.readouterr().err and not own_config.exists() and not tried


def test_a_refused_check_says_to_log_in(claude, quiet, own_config, monkeypatch, capsys):
    monkeypatch.setattr(check, "check_model", lambda m, u, k: {
        "ok": False, "answers": False, "error": "Claude Code is not logged in",
        "fix": "check the key, the model name and the URL"})
    assert main([*SETUP, "--provider", "claude-code"]) == 1
    err = capsys.readouterr().err
    assert "claude auth login" in err and "check the key" not in err and not own_config.exists()


def test_setup_says_when_claude_is_not_installed(no_claude, quiet, own_config, capsys):
    assert main([*SETUP, "--provider", "claude-code"]) == 1                       # nothing is called
    assert "Claude Code is not installed" in capsys.readouterr().err and not own_config.exists()
    assert main([*SETUP, "--provider", "claude-code", "--no-check"]) == 0
    assert "Before a task can run: Claude Code is not installed" in capsys.readouterr().out


def test_adding_an_anthropic_key_beside_it_says_how_to_use_it(claude, quiet, tried, monkeypatch, capsys):
    saved()
    monkeypatch.setattr(sys, "stdin", io.StringIO("sk-ant-new\n"))
    assert main(["setup", "--add-key", "anthropic", "--api-key", "-"]) == 0
    assert 'legato run --model claude-sonnet-5-5 --provider anthropic "..."' in capsys.readouterr().out
    assert config.load().provider == "claude-code" and config.load().keys == {"anthropic": "sk-ant-new"}


# ------------------------------------------------------------ doctor, init, run and MCP
@posix
def test_doctor_says_whether_it_is_logged_in_and_sends_no_http(claude, quiet, tried, monkeypatch, capsys):
    monkeypatch.setattr(doctor, "model_server", lambda *a, **k: pytest.fail("asked over HTTP"))
    saved()
    assert doctor.main([]) == 0
    assert f"ok  Claude Code is logged in ({claude})" in capsys.readouterr().out
    assert doctor.main(["--model"]) == 0 and tried == [("claude-sonnet-5-5", URL, "")]
    script(config.Path(claude), {"loggedIn": False})
    capsys.readouterr()
    st = doctor.checks()["setup"]
    assert st["ok"] is False and "claude auth login" in st["fix"]


def test_doctor_model_says_when_it_is_not_installed(no_claude, quiet, tried, capsys):
    assert doctor.main(["--model", "claude-sonnet-5-5", "--provider", "claude-code"]) == 1
    out = capsys.readouterr().out
    assert "no Claude Code. Fix: Claude Code is not installed" in out and not tried


@pytest.mark.parametrize("use_saved", [True, False])
def test_init_writes_an_agent_that_uses_it(claude, quiet, monkeypatch, tmp_path, capsys, use_saved):
    monkeypatch.setattr(start, "missing", lambda desktop, key_env: [key_env] if key_env else [])
    if use_saved:
        saved()
    out = tmp_path / "agent.py"
    assert main(["init", "--yes", "--desktop", "docker", "--out", str(out),
                 *([] if use_saved else ["--provider", "claude-code"])]) == 0
    src = out.read_text()
    compile(src, str(out), "exec")
    assert f'base_url="{URL}"' in src and 'api_key=""' in src and "native_tools=False" in src and "environ" not in src
    printed = capsys.readouterr().out
    assert "with your Claude Code login" in printed and "Before it runs" not in printed
    assert main([]) == 0
    assert ("Set up: claude-sonnet-5-5" in capsys.readouterr().out) is use_saved


def test_run_and_the_mcp_tool_say_when_it_is_not_installed(no_claude, capsys):
    saved()
    assert main(["run", "a task", "--json"]) == 2
    assert "Claude Code is not installed" in json.loads(capsys.readouterr().out)["error"]
    pytest.importorskip("mcp")
    from legato.mcp_server.run_task import no_key
    said = no_key(config.resolve())
    assert "Claude Code is not installed" in said and "OPENROUTER_API_KEY" not in said

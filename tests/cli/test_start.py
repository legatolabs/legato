"""The first run: `legato` alone says what to do, `legato init` writes an agent.py that runs, `legato run --background`."""
import sys

import pytest

import legato
from legato.cli import start
import legato.desktops.local  # noqa: F401  (loads the module)
from legato.__main__ import main
from legato.loop.harness import RunResult


@pytest.fixture()
def quiet(monkeypatch):
    """No questions, no real checks of this machine."""
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.setattr(start, "missing", lambda desktop, key_env: [])
    monkeypatch.setattr(start, "default_browser", lambda: "Google Chrome")


def test_legato_alone_says_what_to_do(capsys):
    assert main([]) == 0
    out = capsys.readouterr().out
    assert "legato setup" in out and 'legato run "' in out and "legato mcp" in out and "legato doctor" in out
    assert "Not set up yet" in out
    assert "Set up Legato for me: https://legato.computer/setup" in out        # the prompt for a coding agent


def test_legato_alone_shows_the_saved_choice(capsys):
    from legato import config
    config.save(config.Config(provider="openrouter", model="qwen/qwen3.8-27b", base_url="https://openrouter.ai/api/v1",
                              api_key="k", desktop="background", app="Notes"))
    assert main([]) == 0
    assert "Set up: qwen/qwen3.8-27b · background (Notes)" in capsys.readouterr().out


def test_init_writes_an_agent_that_compiles(tmp_path, quiet, monkeypatch, capsys):
    monkeypatch.setattr(sys, "platform", "darwin")
    out = tmp_path / "agent.py"
    assert main(["init", "--yes", "--out", str(out)]) == 0
    src = out.read_text()
    compile(src, str(out), "exec")
    assert 'model="qwen/qwen3.8-27b"' in src and 'base_url="https://openrouter.ai/api/v1"' in src
    assert 'os.environ.get("OPENROUTER_API_KEY", "")' in src
    assert 'app="Google Chrome"' in src     # the default browser: background mode runs a Chrome of its own
    said = capsys.readouterr().out
    assert f'python {out} "{start.EXAMPLE_TASK}"' in said and "your task" not in said + src   # nothing to paste as a task
    assert "print(result.answer)" in src


def test_the_written_agent_runs_the_loop(tmp_path, quiet, monkeypatch):
    out = tmp_path / "agent.py"
    main(["init", "--yes", "--desktop", "local", "--out", str(out)])
    seen = {}

    def fake_run(task, **options):
        seen.update(options)
        seen["task"] = task
        options["on_step"](0, [None], {})
        result = RunResult(task)
        result.done = True
        return result

    monkeypatch.setattr(legato, "run", fake_run)
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setattr(sys, "argv", ["agent.py", "open", "the", "terminal"])
    exec(compile(out.read_text(), str(out), "exec"), {"__name__": "__main__"})
    assert seen["model"] == "qwen/qwen3.8-27b" and seen["api_key"] == "k"
    assert seen["task"] == "open the terminal" and seen["desktop"] == "screen" and seen["max_steps"] == 40


def test_init_local_model_and_docker(tmp_path, quiet):
    out = tmp_path / "a.py"
    assert main(["init", "--yes", "--provider", "local", "--desktop", "docker", "--out", str(out)]) == 0
    src = out.read_text()
    compile(src, str(out), "exec")
    assert 'base_url="http://localhost:8000/v1"' in src and 'api_key=""' in src
    assert 'desktop="docker"' in src


def test_init_any_app_and_a_note_for_untested_ones(tmp_path, quiet, monkeypatch, capsys):
    monkeypatch.setattr(sys, "platform", "darwin")
    out = tmp_path / "a.py"
    assert main(["init", "--yes", "--app", "Notes", "--out", str(out)]) == 0
    assert 'app="Notes"' in out.read_text()
    assert "tested on Safari, Firefox, Google Chrome, TextEdit" in capsys.readouterr().out
    assert main(["init", "--yes", "--app", "Brave Browser", "--out", str(tmp_path / "c.py")]) == 2   # refused
    assert not (tmp_path / "c.py").exists() and "Safari, Firefox and Chrome, not Brave Browser" in capsys.readouterr().err
    assert main(["init", "--yes", "--app", "Firefox", "--out", str(tmp_path / "f.py")]) == 0     # its own Firefox


def test_init_background_is_mac_only(tmp_path, quiet, monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    out = tmp_path / "a.py"
    assert main(["init", "--yes", "--out", str(out)]) == 0
    assert 'desktop="screen"' in out.read_text()                   # off a Mac the default is this screen
    assert main(["init", "--yes", "--desktop", "background", "--force", "--out", str(out)]) == 2


def test_init_does_not_overwrite(tmp_path, quiet):
    out = tmp_path / "agent.py"
    out.write_text("mine")
    assert main(["init", "--yes", "--out", str(out)]) == 2
    assert out.read_text() == "mine"
    assert main(["init", "--yes", "--force", "--out", str(out)]) == 0


def test_init_asks_when_in_a_terminal(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(start, "missing", lambda desktop, key_env: [])
    monkeypatch.setattr(start, "default_browser", lambda: "Safari")
    answers = iter(["3", "https://api.example.com/v1", "my-model", "EXAMPLE_KEY", "1", "TextEdit"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
    out = tmp_path / "a.py"
    assert main(["init", "--out", str(out)]) == 0
    src = out.read_text()
    assert 'model="my-model"' in src and 'base_url="https://api.example.com/v1"' in src
    assert 'os.environ.get("EXAMPLE_KEY", "")' in src and 'app="TextEdit"' in src


def test_init_stopped_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)

    def stop(prompt=""):
        raise KeyboardInterrupt
    monkeypatch.setattr("builtins.input", stop)
    out = tmp_path / "a.py"
    assert main(["init", "--out", str(out)]) == 1
    assert not out.exists()


def test_missing_names_the_key(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    todo = start.missing("docker", "OPENROUTER_API_KEY")
    assert any("export OPENROUTER_API_KEY" in t and "openrouter.ai/keys" in t for t in todo)
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    assert not any("OPENROUTER_API_KEY" in t for t in start.missing("docker", "OPENROUTER_API_KEY"))


def test_default_browser_off_a_mac(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    assert start.default_browser() is None


def test_run_background_works_in_one_app(monkeypatch, capsys):
    seen = {}

    def fake_background(app, **kw):
        seen["app"] = app
        raise RuntimeError("stop here")
    import legato.desktops.background
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(legato.desktops.background, "background", fake_background)
    assert main(["run", "a task", "--model", "m", "--base-url", "http://localhost:8000/v1", "--background", "Safari"]) == 2
    assert seen["app"] == "Safari"
    assert "stop here" in capsys.readouterr().err
    assert main(["run", "write a note in Notes", "--model", "m", "--base-url", "http://localhost:8000/v1",
                 "--app", "TextEdit"]) == 2
    assert seen["app"] == "TextEdit"


# ------------------------------------------------------------ a missing package or sandbox: one line, no traceback
def test_mcp_without_the_mcp_package(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "legato.mcp_server", None)          # as if `mcp` were not installed
    assert main(["mcp"]) == 2
    assert capsys.readouterr().err.startswith("legato: ")


def test_rl_alone_lists_its_commands(capsys):
    assert main(["rl"]) == 2
    out = capsys.readouterr().out
    assert "probe" in out and "collect" in out


def test_a_sandbox_that_cannot_start(tmp_path, capsys):
    f = tmp_path / "desk.py"
    f.write_text("def desktop(w, h):\n    raise RuntimeError('Docker is installed but not running')\n")
    assert main(["run", "a task", "--model", "m", "--base-url", "http://localhost:8000/v1", "--sandbox", f"{f}:desktop"]) == 2
    err = capsys.readouterr().err
    assert err.startswith("legato: cannot start --sandbox") and "Docker is installed but not running" in err


def test_background_without_the_mac_extras(monkeypatch):
    from legato.desktops.background import MacApp
    monkeypatch.setitem(sys.modules, "ApplicationServices", None)
    with pytest.raises(ImportError, match=r'pip install "legatolabs\[local\]"'):
        MacApp("Safari")


def test_a_key_in_the_environment_is_not_called_set_up(tmp_path, quiet, monkeypatch, capsys):
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    assert main([]) == 0
    out = capsys.readouterr().out
    assert "Set up:" not in out and "legato setup saves a choice" in out
    assert "using OPENROUTER_API_KEY from the environment with the default model (qwen/qwen3.8-27b)" in out
    # legato init takes that default too, without asking which model
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda *a: pytest.fail("asked a question"))
    agent = tmp_path / "agent.py"
    assert main(["init", "--desktop", "docker", "--out", str(agent)]) == 0
    src = agent.read_text()
    assert 'model="qwen/qwen3.8-27b"' in src and 'os.environ.get("OPENROUTER_API_KEY", "")' in src
    assert "Using OPENROUTER_API_KEY from the environment with the default model" in capsys.readouterr().out


def test_init_writes_what_setup_found_the_model_needs(tmp_path, quiet):
    from legato import config
    config.save(config.Config(provider="openrouter", model="m/x", base_url="https://openrouter.ai/api/v1", api_key="k",
                              coords="pixels", tool_calls="json"))
    agent = tmp_path / "agent.py"
    assert main(["init", "--yes", "--desktop", "docker", "--out", str(agent)]) == 0
    src = agent.read_text()
    assert 'coords="pixels",' in src and "native_tools=False," in src
    compile(src, str(agent), "exec")


def test_init_uses_the_saved_desktop_without_asking_and_no_answer_is_the_default(tmp_path, monkeypatch, capsys):
    """`legato init` asked "Which desktop?" with one saved, and an empty stdin ended it with nothing written."""
    from legato import config
    monkeypatch.setattr(start, "missing", lambda desktop, key_env: [])
    monkeypatch.setattr("legato.safety.at_terminal", lambda: True)
    config.save(config.Config(provider="openrouter", model="m", base_url="https://openrouter.ai/api/v1", api_key="k",
                              desktop="docker"))
    monkeypatch.setattr("builtins.input", lambda *a: pytest.fail("asked a question"))
    assert main(["init", "--out", str(tmp_path / "a.py")]) == 0
    assert 'desktop="docker"' in (tmp_path / "a.py").read_text()

    def no_answer(prompt=""):
        raise EOFError
    monkeypatch.setattr("builtins.input", no_answer)
    config.path().unlink()                                   # nothing saved: the questions, each with no answer
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setattr(sys, "platform", "linux")
    assert main(["init", "--out", str(tmp_path / "b.py")]) == 0
    assert 'desktop="screen"' in (tmp_path / "b.py").read_text() and "no answer: taking the defaults" in capsys.readouterr().out


@pytest.mark.parametrize("spec", ["e2b", "docker:registry.example/desktop:custom", "pkg.adapter:desktop", "file"])
def test_generated_agent_runs_on_saved_desktop(tmp_path, quiet, monkeypatch, spec):
    import runpy
    from types import SimpleNamespace
    from legato import config

    if spec == "file":
        adapter = tmp_path / "engineer's desktop.py"
        adapter.touch()
        spec = f"{adapter}:make"
    config.save(config.Config(provider="custom", model='quoted"model', base_url="http://localhost/v1",
                              api_key="never-write-this", desktop=spec))
    agent = tmp_path / "agent.py"
    assert main(["init", "--yes", "--out", str(agent)]) == 0
    assert "never-write-this" not in agent.read_text()
    calls = []
    def run(task, **options):
        calls.append((task, options))
        return SimpleNamespace(answer="", report=lambda: "failed", done=False, status="failed")
    monkeypatch.setattr(legato, "run", run)
    monkeypatch.setattr(sys, "argv", [str(agent), "my", "task"])
    with pytest.raises(SystemExit) as err:
        runpy.run_path(str(agent))
    assert err.value.code == 1 and len(calls) == 1
    task, options = calls[0]
    assert task == "my task" and options["desktop"] == spec
    assert options["model"] == 'quoted"model' and options["api_key"] is None


def test_bad_adapter_cannot_overwrite_agent(tmp_path, quiet, capsys):
    agent = tmp_path / "agent.py"
    agent.write_text("keep me")
    assert main(["init", "--yes", "--desktop", f"{tmp_path}/missing.py:make",
                 "--out", str(agent), "--force"]) == 2
    assert "no file" in capsys.readouterr().err and agent.read_text() == "keep me"

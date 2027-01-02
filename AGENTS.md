# AGENTS.md

Legato is a fast computer-use runtime for any model, with four ways in that share one agent: the Mac app
(`app/macos`), `legato run` (terminal), `legato mcp` (MCP server for coding agents) and the Python package
(`legato.run`, `legato.Harness`, `legato.attach`). `legato setup` saves the model and desktop the last three use.
`legato rl` runs RL rollouts. PyPI name `legatolabs`, import name `legato`.

## Work on this repo

- Setup: `pip install -e ".[dev]"`
- Test: `pytest -q`. No network, model or sandbox is needed. Tests that need Xvfb or Docker skip without them
  (`LEGATO_TEST_DOCKER_IMAGE=<image>` runs the Docker one).
- Site: `cd site && npm ci && node build.mjs`. It renders `docs/*.md` into `site/dist`.
- Layout (`legato/`, by layer, lowest first):
  - Base: `actions.py`, `model.py` (the model client: timeouts, retries, a busy server; `legato.rl.policy` is the
    same module), `claude_code.py` (that client answered by the installed `claude` in place of HTTP), `safety/`
    (`rules.py`: what needs the person's yes; `confirm.py`: asking for it), `config.py` (the saved model and
    desktop), `tools.py` (`bash`, `applescript`).
  - `desktops/`: `env.py` (`attach`: E2B, `shell=`, screenshot/execute), `local.py` (this computer; `oses/` holds what
    differs by OS), `background/` (one Mac app's window in the background, and `legato.local()`), `settle.py` and
    `visual_wait.py` (waiting for the screen), `page.py` (the web page in front); `providers.py`: `--sandbox`
    choices (e2b, local, docker, yours).
  - `loop/`: `harness.py` (the loop) over `history.py` (what the model is sent), `decide.py` (the model call),
    `dispatch.py` (running a plan's steps and tools) and `limits.py`; `result.py`, `plan.py`, `point.py` (planner
    and pointer), `requirements.py`, `check.py` (`legato.config.check_model`).
  - `agent.py`: the agent each desktop gets (`agent_for`) and `legato.run`, which `legato run` and `desktop_run_task`
    use too. `app_engine/`: the Mac app's engine (`engine.py`, a task in `run.py`).
  - Front ends: `mcp_server/` (`server.py` registers the tool groups, which share `state.py`'s `Desktops`),
    `cli/` (`setup.py`, `start.py`, `doctor.py`), `__main__.py` (`legato`), `mac_vm.py`, `rl/`.
  - `env.py`, `winread.py` and `requirements.py` at the top only re-export the names the docs and examples use.
  - `app/macos/`: Legato for Mac (Swift, menu bar), with `legato/app_engine/` as its engine; `build.sh` for this
    Mac, `release.sh` for a notarized `.dmg` (the `mac-app` workflow runs it on each `v*` tag).
  - `legato/rl/`: rollouts and benchmarks.
  - `docker/desktop/`: the desktop image for `--sandbox docker`.
  - `plugins/legato/` (the Claude Code plugin, listed by `.claude-plugin/marketplace.json`; its skills and LICENSE
    are copies of the root ones: `python scripts/sync_plugin.py`), `.cursor-plugin/`, `plugin.json`, `mcp.json`,
    `gemini-extension.json`, `mcpb/`, `server.json`: how editors and registries install the MCP server. Several must
    stay at the root. Change the version only with `python scripts/bump_version.py X.Y.Z`, which writes it into all
    of them (`tests/repo/test_versions.py` checks).
  - `docs/`: user docs. `docs/setup.md` is what "Set up Legato for me: https://legato.computer/setup" reads; keep
    its steps runnable by a coding agent.
  - `personas/`: who uses the harness, the MCP and the Mac app, most likely first.
  - `site/`: legato.computer.
- Rules:
  - Keep public APIs typed.
  - Modules import in the layers above, never up and never in a circle (`tests/repo/test_layers.py`). To break a
    cycle, move the code down; import inside a function only for an optional or heavy package. Nothing inside
    imports `legato` itself.
  - Keep docs short.
  - Every number in the docs comes from `docs/benchmarks.md`, which has its raw data in `benchmarks/results/`.
  - This repo is public, and so are its commit messages, PR descriptions and comments. Write them for an outside
    reader: what changed, why, and how it was checked. Leave out private repos and run ids, machine and account
    details, plans and who decided what. Commit with a GitHub noreply address.

## Use Legato from another project

Read [llms.txt](llms.txt) first. It is a short index with install, the minimal example and the common mistakes.

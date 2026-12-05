# Tests

`pytest -q` runs everything below except `manual/`. No network, model or sandbox is needed; tests that need Xvfb,
Docker or a real Mac skip without them.

| Folder | What it tests |
| --- | --- |
| `loop/` | The agent loop: `legato.Harness`, plan and point modes, requirements, tools, settling, visual waits, safety. |
| `desktops/` | Each desktop: this computer (`legato.local`), background mode, focus, Windows and X11 input, the native helper, bring your own sandbox, Docker cleanup. |
| `mcp_server/` | `legato mcp`: its tools, long tasks and shutdown. |
| `mac_app/` | The Mac app's engine (`legato/app_engine.py`). |
| `cli/` | `legato setup`, `legato doctor`, the first run and the install scripts. |
| `rl/` | `legato rl` and the benchmarks. |
| `mac_vm/` | The macOS VM tooling and the scripts in `manual/mac_vm`, without a VM. |
| `repo/` | The repo itself: docs, versions, public text, import layers. |

Tests import each other's fakes by module name (`from test_harness import server`); `conftest.py` puts every folder
on `sys.path`, so module names stay unique across folders.

## Run by hand: `manual/`

Pytest does not collect these. Run them from the repo root.

- `manual/desktop/`: smoke runs on a real desktop. CI runs them in `.github/workflows/`.
  - `python tests/manual/desktop/local_smoke.py`: `legato.local()` on this computer (`local-desktop.yml`).
  - `python tests/manual/desktop/focus_smoke.py`: window focus on Windows and Linux (`local-desktop.yml`).
  - `xvfb-run -a python tests/manual/desktop/time_smoke.py`: long-task timing on X11 (`ci.yml`).
  - `python tests/manual/desktop/installed_smoke.py`: the installed wheel (`ci.yml`).
  - `python tests/manual/desktop/long_task_smoke.py [--sandbox docker]`: the long multi-app task
    (`long-task-e2e.yml`); `long_task_scenario.py` is its script, shared with `loop/test_long_task_e2e.py`.
  - `mac_receipt.py` and `windows_wheel.py` are run by `local_smoke.py`.
- `manual/mac_vm/`: input isolation on macOS VMs. See [mac_vm_acceptance.md](manual/mac_vm/mac_vm_acceptance.md) and
  [mac_vm_parallel.md](manual/mac_vm/mac_vm_parallel.md).

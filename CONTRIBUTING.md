# Contributing

- `pip install -e ".[dev]"`, then `pytest -q`. The tests need no network, no model and no sandbox. One test needs
  Xvfb and xdotool, and skips without them.
- Results on new models or sandboxes are welcome. Open an issue with:
  - the model;
  - the provider;
  - the coordinate setting;
  - `result.report()` from a few runs.
- Benchmark claims in the docs come with their method and raw data. Please keep it that way: a number without a
  range or a reproduction command does not go in.
- Edited `skills/`? Run `python scripts/sync_plugin.py` to copy it into the Claude Code plugin. A release sets its
  version with `python scripts/bump_version.py X.Y.Z`; don't edit version numbers by hand.
- Found a security problem? Report it privately: see [SECURITY.md](SECURITY.md).
- Everyone here follows the [code of conduct](CODE_OF_CONDUCT.md).

## Working on the Mac app

Use `cd app/macos && swift test` for the Swift source and unit tests on macOS.
Run `app/macos/build.sh --open` from the repository root for a local development
bundle. Use Python 3.10 or newer. To choose a virtual environment explicitly,
set `LEGATO_ENGINE_PYTHON` to its Python executable. Set `LEGATO_SIGN_ID` to a
stable signing identity to preserve permission grants across rebuilds.
Open the engine log from Settings → Advanced. Run the first-launch and accessibility
checks described in [TESTING.md](app/macos/TESTING.md) before release.

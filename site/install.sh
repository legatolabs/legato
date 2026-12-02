#!/bin/sh
# Legato in one step: install it, then add it to the coding agents on this computer (Claude Code, Codex, opencode,
# Cursor, Claude Desktop). No API key is needed: your coding agent drives the desktop with its own model.
#
#   curl -LsSf https://legato.computer/install.sh | sh
#   curl -LsSf https://legato.computer/install.sh | LEGATO_MCP=claude sh     # only Claude Code (none: no agent)
#
# It uses uv (https://docs.astral.sh/uv/), installing it first if it is missing: uv brings its own Python, so the
# Python on this computer does not matter. Without uv it falls back to a virtualenv in ~/.local/share/legato.
set -eu

say() { printf '%s\n' "$*"; }
fail() { say "legato install: $*" >&2; exit 1; }

BIN="$HOME/.local/bin"
UV=$(command -v uv 2>/dev/null || true)
[ -z "$UV" ] && [ -x "$BIN/uv" ] && UV="$BIN/uv"
if [ -z "$UV" ]; then
  say "Installing uv (from astral.sh) ..."
  if curl -LsSf https://astral.sh/uv/install.sh | sh >/dev/null 2>&1 && [ -x "$BIN/uv" ]; then
    UV="$BIN/uv"
  fi
fi

if [ -n "$UV" ]; then
  say "Installing Legato ..."
  "$UV" tool install --quiet --upgrade legatolabs || fail "uv could not install legatolabs"
  LEGATO="$("$UV" tool dir --bin)/legato"
else
  # no uv: a virtualenv with this computer's Python (3.10 or newer)
  PY=""
  for p in python3.13 python3.12 python3.11 python3.10 python3; do
    if command -v "$p" >/dev/null 2>&1 && "$p" -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>/dev/null; then
      PY=$(command -v "$p"); break
    fi
  done
  [ -n "$PY" ] || fail "needs uv or Python 3.10 or newer: https://docs.astral.sh/uv/getting-started/installation/"
  VENV="$HOME/.local/share/legato/venv"
  say "Installing Legato (into $VENV) ..."
  "$PY" -m venv "$VENV" || fail "$PY could not make a virtualenv (on Debian and Ubuntu: sudo apt install python3-venv)"
  "$VENV/bin/python" -m pip install --quiet --upgrade pip legatolabs || fail "pip could not install legatolabs"
  mkdir -p "$BIN" && ln -sf "$VENV/bin/legato" "$BIN/legato"
  LEGATO="$VENV/bin/legato"
fi

say "$("$LEGATO" --version)"
MCP="${LEGATO_MCP:-all}"
ADDED=0
if [ "$MCP" != "none" ] && "$LEGATO" setup --mcp "$MCP"; then ADDED=1; fi
case ":$PATH:" in *":$(dirname "$LEGATO"):"*) ;; *) say "(legato is in $(dirname "$LEGATO"); open a new terminal to have it on your PATH)" ;; esac
if [ "$ADDED" = 1 ]; then
  say "To run tasks from a terminal or Python too (legato run), run: legato setup"
else
  say "Legato is installed. To use it from a terminal or Python, run: legato setup"
  say "With a coding agent installed later: legato setup --mcp claude (or codex, opencode, cursor)"
fi

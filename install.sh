#!/bin/sh
# Canonical install script for tiberius — local agent memory layer.
# This repo copy is the source of truth; the canonical one-liner runs it
# from GitHub:
#   curl -fsSL https://raw.githubusercontent.com/Greg-GB/tiberius/main/install.sh | sh
# Hosted mirror: https://byram.ai/install/tiberius (keep the two in sync).
# env knobs: TIBERIUS_VERSION (default: repo tip) · PREFIX (default: ~/.local)
# Source: this repo (Python 3.11+). No binary, no compiler.
set -eu
V="${TIBERIUS_VERSION:-}"
PREFIX="${PREFIX:-$HOME/.local}"
SRC="git+https://github.com/Greg-GB/tiberius"
if [ -n "$V" ]; then SRC="${SRC}@${V}"; fi
if command -v pipx >/dev/null 2>&1; then
  pipx install --force "$SRC"
elif command -v python3 >/dev/null 2>&1; then
  VENV="$PREFIX/share/tiberius-venv"
  python3 -m venv "$VENV"
  "$VENV/bin/pip" install --quiet --upgrade "$SRC"
  mkdir -p "$PREFIX/bin"
  ln -sf "$VENV/bin/tiberius" "$PREFIX/bin/tiberius"
else
  echo "tiberius: needs pipx or python3+venv on PATH" >&2
  exit 1
fi
echo "tiberius: installed (command: tiberius; make sure $PREFIX/bin is on PATH)"
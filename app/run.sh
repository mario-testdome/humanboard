#!/bin/bash
# Start the program from this folder: bash run.sh [settings file, default settings.toml]
# Python environment: $HUMANBOARD_VENV, else ./.venv (the setup wizard or tools/setup.sh creates it).
cd "$(dirname "$0")"
VENV="${HUMANBOARD_VENV:-.venv}"
[ -x "$VENV/bin/python" ] || { echo "No Python environment in $VENV: run bash setup.sh (or bash tools/setup.sh) first" >&2; exit 1; }
exec "$VENV/bin/python" -m humanboard --config "${1:-settings.toml}"

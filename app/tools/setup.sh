#!/bin/bash
# Python environment for the app in ./.venv (aiohttp + python-chess, exact versions from requirements.lock).
# Usage: bash tools/setup.sh [--dev]   (--dev adds pytest)
set -euo pipefail
APP="$(cd "$(dirname "$0")/.." && pwd)"
cd "$APP"
command -v python3 >/dev/null || { echo "python3 is missing (Ubuntu: apt install python3 python3-venv)"; exit 1; }
[ -x .venv/bin/python ] || python3 -m venv .venv
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q -r requirements.lock
if [ "${1:-}" = "--dev" ]; then .venv/bin/pip install -q "pytest>=8"; fi
.venv/bin/python -c "import aiohttp, chess; print('ok: aiohttp', aiohttp.__version__, '/ python-chess', chess.__version__)"

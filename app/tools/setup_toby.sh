#!/bin/bash
# Install Toby 2 (Linux light package, unmodified) for the app, into /opt/toby by default.
#   bash tools/setup_toby.sh                       download it from toby.tribychess.org (checked against its manifest)
#   bash tools/setup_toby.sh ZIP [SHA256] [DEST]   install a zip you downloaded yourself
# The work is done by tools/get_toby.py (Python standard library only). The package also contains Stockfish 19,
# which the app uses for its own evaluations. Toby © Yosha Iglesias, toby.tribychess.org (AGPL v3). Keep it unmodified.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
ARGS=()
[ -n "${1:-}" ] && ARGS+=(--zip "$1")
[ -n "${2:-}" ] && ARGS+=(--sha256 "$2")
[ -n "${3:-}" ] && ARGS+=(--dest "$3")
exec python3 "$HERE/get_toby.py" "${ARGS[@]}"

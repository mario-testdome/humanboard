#!/bin/bash
# Install Toby 2 (Linux package, unmodified) for the app: Light (CPU) into /opt/toby, Full (NVIDIA GPU) into
# /opt/toby-full.
#   bash tools/setup_toby.sh                       download Light from toby.tribychess.org (checked against its manifest)
#   bash tools/setup_toby.sh full                  the same for Full (about 3.7 GB)
#   bash tools/setup_toby.sh [full] ZIP [SHA256] [DEST]   install a zip you downloaded yourself
# The work is done by tools/get_toby.py (Python standard library only). The package also contains Stockfish, which
# the app uses for the AI coach. Toby © Yosha Iglesias, toby.tribychess.org (AGPL v3). Keep it unmodified.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
ARGS=()
if [ "${1:-}" = full ] || [ "${1:-}" = light ]; then ARGS+=(--package "$1"); shift; fi
[ -n "${1:-}" ] && ARGS+=(--zip "$1")
[ -n "${2:-}" ] && ARGS+=(--sha256 "$2")
[ -n "${3:-}" ] && ARGS+=(--dest "$3")
exec python3 "$HERE/get_toby.py" "${ARGS[@]}"

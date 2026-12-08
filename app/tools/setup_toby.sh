#!/bin/bash
# Install Toby 2 (Linux light package, unmodified) for the app.
#   1. Download Toby-linux-light from https://toby.tribychess.org (and note its SHA-256 from toby_manifest.json).
#   2. bash tools/setup_toby.sh /path/to/Toby-linux-light-2.0-<date>.zip [sha256] [target dir, default /opt/toby]
# The package also contains Stockfish 19, which the app uses for its own evaluations.
# Toby © Yosha Iglesias, toby.tribychess.org (AGPL v3). Keep it unmodified.
set -euo pipefail
ZIP="${1:?path to the Toby Linux zip}"
SHA="${2:-}"
DEST="${3:-/opt/toby}"
if [ -n "$SHA" ]; then
  echo "$SHA  $ZIP" | sha256sum -c - || { echo "checksum does not match: wrong or damaged download"; exit 1; }
else
  echo "no checksum given: compare this with toby_manifest.json yourself:"; sha256sum "$ZIP"
fi
command -v unzip >/dev/null || { echo "unzip is missing (Ubuntu: apt install unzip)"; exit 1; }
mkdir -p "$DEST"
unzip -q -o "$ZIP" -d "$DEST"
TOBY="$DEST/Toby/toby"
SF="$DEST/Toby/stockfish/stockfish"
chmod +x "$TOBY" "$SF"
echo "Toby: $TOBY"; echo "Stockfish: $SF"
# handshake: the engine must answer uciok (the first start takes a few seconds)
# (read all of its output first: grep -q would close the pipe early and Toby would fail on a broken pipe)
OUT="$(printf 'uci\nquit\n' | timeout 120 "$TOBY" 2>&1 || true)"
if grep -q '^uciok' <<< "$OUT"; then
  echo "Toby answers. If you did not use /opt/toby, set path under [advanced.toby] and [advanced.stockfish] in settings.toml."
else
  echo "Toby did not answer; needs Linux x86-64 with glibc 2.35+ (Ubuntu 22.04 or newer)"; exit 1
fi

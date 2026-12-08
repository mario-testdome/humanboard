#!/bin/bash
# Copy the parts of chessground / chessops / @badrap/result the widget uses (after fetch_vendor.sh) into web/vendor.
set -e
APP="$(cd "$(dirname "$0")/.." && pwd)"
W=/tmp/cgpkg
V="$APP/web/vendor"
rm -rf "$V" && mkdir -p "$V/chessground" "$V/chessops" "$V/result"
cp "$W/chessground/package/dist/chessground.min.js" "$V/chessground/"
cp "$W/chessground/package/assets/"chessground.{base,brown,cburnett}.css "$V/chessground/"
cp "$W/chessground/package/LICENSE" "$V/chessground/LICENSE"
for f in "$W"/chessops/package/dist/*.js; do
  # skip files that import Node-only or self-referencing package paths (not needed in the browser)
  if grep -q "from 'fs'\|from 'chessops/" "$f"; then echo "skip $(basename "$f")"; continue; fi
  cp "$f" "$V/chessops/"
done
cp "$W/chessops/package/LICENSE.txt" "$V/chessops/LICENSE.txt"
cp "$W/result/package/dist/mjs/index.mjs" "$V/result/index.mjs"
cp "$W/result/package/LICENSE"* "$V/result/" 2>/dev/null || true
grep -h '"version"' "$W"/chessground/package/package.json "$W"/chessops/package/package.json "$W"/result/package/package.json
du -sh "$V"/*

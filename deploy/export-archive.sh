#!/bin/bash
# The finished tournament for an archive server, in one file: humanboard-archive.tar.gz in the folder of the repository,
# with the saved games (archive/humanboard.sqlite, a consistent copy taken while HumanBoard runs) and the settings
# (app/settings.toml; the API key is not included: an archive server writes no AI texts).
#   sudo bash deploy/export-archive.sh
# Then copy the file into the repository folder on the small server and run there
#   sudo bash deploy/docker-server.sh archive [ADDRESS] [WEBSITE]
# Windows with Docker Desktop: run it from WSL as root, like docker-server.sh.
set -euo pipefail
cd "$(dirname "$0")/.."
[ "$(id -u)" = 0 ] || { echo "Run it with sudo."; exit 1; }
[ -f app/settings.toml ] || { echo "No app/settings.toml here: run this on the tournament server."; exit 1; }
C=(docker compose -f compose.yaml)
if ! "${C[@]}" ps --status running --services 2>/dev/null | grep -qx app; then
  echo "HumanBoard is not running here: start it first (sudo bash deploy/docker-server.sh)."
  exit 1
fi
echo "== Copying the saved games"
"${C[@]}" exec -T app python -m humanboard.store export /app/store/export.sqlite
"${C[@]}" exec -T app python -m humanboard.store info /app/store/export.sqlite
mkdir -p archive
"${C[@]}" cp app:/app/store/export.sqlite archive/humanboard.sqlite
"${C[@]}" exec -T app rm -f /app/store/export.sqlite
tar czf humanboard-archive.tar.gz archive/humanboard.sqlite app/settings.toml
echo "== Done: $(pwd)/humanboard-archive.tar.gz ($(du -h humanboard-archive.tar.gz | cut -f1))"
echo "Copy it to the small server (e.g. scp humanboard-archive.tar.gz user@server:humanboard/), then run there:"
echo "  sudo bash deploy/docker-server.sh archive [ADDRESS] [WEBSITE]"

#!/bin/bash
# HumanBoard in Docker on a fresh Ubuntu server, in one command (from the folder of the repository):
#   sudo bash deploy/docker-server.sh demo [ADDRESS] [WEBSITE]
#   sudo bash deploy/docker-server.sh tournament [ADDRESS] [WEBSITE]
# ADDRESS: the page's address, e.g. live.example.org, already pointing at this server (DNS); HTTPS is set up for
#          it. Without it the page is served over plain HTTP at the server's IP address.
# WEBSITE: the site that shows the page in an iframe, e.g. https://example.org (space-separated if several).
# It installs Docker if needed, writes .env, asks the tournament questions (tournament, first time only), and
# starts everything; Toby 2 is downloaded on the first start (about 700 MB). Run it again after git pull.
set -euo pipefail
MODE="${1:-}"
ADDRESS="${2:-}"
WEBSITE="${3:-}"
cd "$(dirname "$0")/.."
case "$MODE" in
  demo) FILE=compose.demo.yaml ;;  # own settings (AI coach...): sudo bash setup.sh --settings-only first
  tournament) FILE=compose.yaml ;;
  *) echo "usage: sudo bash deploy/docker-server.sh demo|tournament [ADDRESS] [WEBSITE]"; exit 1 ;;
esac
[ "$(id -u)" = 0 ] || { echo "Run it with sudo."; exit 1; }

if ! docker compose version >/dev/null 2>&1; then
  echo "== Installing Docker"
  apt-get update -q
  apt-get install -y -q docker.io docker-compose-v2
  systemctl enable --now docker
fi

echo "== Settings"
{
  echo "DOMAIN=${ADDRESS:-:80}"
  echo "EMBEDDED_IN=$WEBSITE"
} > .env
cat .env
FILES=(-f "$FILE")
if [ "$MODE" = tournament ]; then
  [ -f app/settings.toml ] || python3 app/tools/wizard.py --settings-only
fi
if [ -f app/settings.toml ]; then
  [ -f app/secrets.env ] || : > app/secrets.env
  if [ "$MODE" = demo ]; then
    echo "Using the demo settings in app/settings.toml"
    FILES+=(-f deploy/compose.demo-settings.yaml)
  fi
fi

if command -v ufw >/dev/null && ufw status | grep -q "Status: active"; then
  ufw allow 80/tcp && ufw allow 443/tcp
fi

echo "== Starting (the first time it also downloads Toby 2, which takes a few minutes)"
docker compose "${FILES[@]}" up -d --build
docker compose "${FILES[@]}" logs toby | tail -3
echo
PAGE="http://<IP address of this server>"
[ -n "$ADDRESS" ] && PAGE="https://$ADDRESS"
echo "Done. The page: $PAGE"
echo "Logs: docker compose ${FILES[*]} logs -f app      Status: <page>/api/status"

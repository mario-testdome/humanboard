#!/bin/bash
# HumanBoard in Docker on an Ubuntu server, in one command (from the folder of the repository). This is the way to
# install it on a server; run it again after git pull or after changing the settings.
#   sudo bash deploy/docker-server.sh                     the settings in app/settings.toml (asked the first time)
#   sudo bash deploy/docker-server.sh demo [ADDRESS] [WEBSITE]          the demo, also without settings
#   sudo bash deploy/docker-server.sh tournament [ADDRESS] [WEBSITE]
#   sudo bash deploy/docker-server.sh archive [ADDRESS] [WEBSITE]       a finished tournament on a small server: needs
#          humanboard-archive.tar.gz (deploy/export-archive.sh on the tournament server) in this folder; computes
#          nothing, so no GPU, no Toby download and almost no CPU
# ADDRESS: the page's address, e.g. live.example.org, already pointing at this server (DNS); HTTPS is set up for
#          it. Default: domain from app/settings.toml; without one, plain HTTP at the server's IP address.
# WEBSITE: the site that shows the page in an iframe, e.g. https://example.org (space-separated if several).
#          Default: embedded_in from app/settings.toml.
# It installs Docker if needed and, on a machine with an NVIDIA GPU, the NVIDIA Container Toolkit, so that Toby Full
# runs on the GPU (compose.gpu.yaml); without a GPU Toby Light runs on the CPU. HUMANBOARD_GPU=off forces the CPU.
# Toby 2 is downloaded on the first start (Light about 700 MB, Full about 3.7 GB).
# Windows with Docker Desktop (WSL2 backend): run it from WSL as root, e.g.
#   wsl -d Ubuntu-24.04 -u root -- bash /mnt/c/.../humanboard/deploy/docker-server.sh
# Docker Desktop passes an NVIDIA GPU through by itself; the page is then at http://localhost.
set -euo pipefail
MODE="${1:-}"
ADDRESS="${2:-}"
WEBSITE="${3:-}"
cd "$(dirname "$0")/.."
[ "$(id -u)" = 0 ] || { echo "Run it with sudo."; exit 1; }
case "$MODE" in
  ""|demo|tournament|archive) ;;
  *) echo "usage: sudo bash deploy/docker-server.sh [demo|tournament|archive] [ADDRESS] [WEBSITE]"; exit 1 ;;
esac
if [ "$MODE" = archive ]; then
  if [ -f humanboard-archive.tar.gz ]; then
    echo "== Unpacking humanboard-archive.tar.gz (saved games and settings)"
    tar xzf humanboard-archive.tar.gz
    chmod -R a+rX archive
  fi
  [ -f archive/humanboard.sqlite ] && [ -f app/settings.toml ] || {
    echo "No archive here: copy humanboard-archive.tar.gz (made by deploy/export-archive.sh on the tournament"
    echo "server) into $(pwd) and run this again."
    exit 1
  }
fi

# Windows (WSL): Docker Desktop provides Docker and the GPU pass-through; nothing is installed here
DESKTOP=""
grep -qi microsoft /proc/version 2>/dev/null && DESKTOP=1
if [ -n "$DESKTOP" ]; then
  if [ "$(docker info --format '{{.OperatingSystem}}' 2>/dev/null)" != "Docker Desktop" ]; then
    echo "Docker Desktop is not reachable from this WSL distro. Start Docker Desktop and turn on"
    echo "Settings > Resources > WSL integration for this distro, then run this again."
    exit 1
  fi
elif ! docker compose version >/dev/null 2>&1; then
  echo "== Installing Docker"
  apt-get update -q
  apt-get install -y -q docker.io docker-compose-v2
  systemctl enable --now docker
fi

echo "== Settings"
if [ ! -f app/settings.toml ] && [ "$MODE" != demo ]; then
  python3 app/tools/wizard.py
fi
setting() {  # setting SECTION KEY: a value from app/settings.toml ("" if missing)
  [ -f app/settings.toml ] || { echo ""; return; }
  python3 - "$1" "$2" <<'EOF'
import sys, tomllib
d = tomllib.load(open("app/settings.toml", "rb")).get(sys.argv[1], {})
v = d.get(sys.argv[2], "")
if isinstance(v, bool):
    v = "on" if v else "off"
elif isinstance(v, str):
    v = " ".join(x.strip() for x in v.split(",") if x.strip())  # embedded_in: commas -> spaces (Caddy)
elif isinstance(v, list):
    v = " ".join(v)
print(v)
EOF
}
if [ -z "$MODE" ]; then
  [ "$(setting demo enabled)" = on ] && MODE=demo || MODE=tournament
fi
[ -n "$ADDRESS" ] || ADDRESS="$(setting website domain)"
[ -n "$WEBSITE" ] || WEBSITE="$(setting website embedded_in)"
{
  echo "DOMAIN=${ADDRESS:-:80}"
  echo "EMBEDDED_IN=$WEBSITE"
} > .env
cat .env

if [ "$MODE" = demo ]; then FILES=(-f compose.demo.yaml)
elif [ "$MODE" = archive ]; then FILES=(-f compose.archive.yaml)
else FILES=(-f compose.yaml); fi
if [ -f app/settings.toml ]; then
  [ -f app/secrets.env ] || : > app/secrets.env
  if [ "$MODE" = demo ]; then
    echo "Using the demo settings in app/settings.toml"
    FILES+=(-f deploy/compose.demo-settings.yaml)
  fi
fi

if [ "$MODE" = archive ]; then
  echo "== Archive: nothing is computed (no GPU, no Toby)"
elif [ "${HUMANBOARD_GPU:-}" != off ] && command -v nvidia-smi >/dev/null && nvidia-smi -L >/dev/null 2>&1; then
  echo "== NVIDIA GPU: $(nvidia-smi --query-gpu=name --format=csv,noheader | head -1)"
  if [ -n "$DESKTOP" ]; then
    :  # Docker Desktop passes the GPU through by itself
  elif ! command -v nvidia-ctk >/dev/null; then
    echo "== Installing the NVIDIA Container Toolkit (https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/)"
    apt-get install -y -q curl gpg
    curl -fsSL https://nvidia.github.io/libnvidia-container/gpgkey \
      | gpg --dearmor --yes -o /usr/share/keyrings/nvidia-container-toolkit-keyring.gpg
    curl -fsSL https://nvidia.github.io/libnvidia-container/stable/deb/nvidia-container-toolkit.list \
      | sed 's#deb https://#deb [signed-by=/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg] https://#g' \
      > /etc/apt/sources.list.d/nvidia-container-toolkit.list
    apt-get update -q
    apt-get install -y -q nvidia-container-toolkit
  fi
  if [ -z "$DESKTOP" ] && ! docker info 2>/dev/null | grep -qi 'runtimes:.*nvidia'; then
    nvidia-ctk runtime configure --runtime=docker
    systemctl restart docker
  fi
  FILES+=(-f compose.gpu.yaml)
else
  echo "== No NVIDIA GPU in use: Toby Light on the CPU"
fi

if [ -z "$DESKTOP" ] && command -v ufw >/dev/null && ufw status | grep -q "Status: active"; then
  ufw allow 80/tcp && ufw allow 443/tcp
fi

echo "== Starting (the first time it also downloads Toby 2, which takes a few minutes)"
docker compose "${FILES[@]}" up -d --build
[ "$MODE" = archive ] || docker compose "${FILES[@]}" logs toby | tail -3
echo
PAGE="http://<IP address of this server>"
[ -n "$DESKTOP" ] && PAGE="http://localhost"
[ -n "$ADDRESS" ] && PAGE="https://$ADDRESS"
echo "Done. The page: $PAGE"
if [ -n "$ADDRESS" ]; then
  echo "Code for the website:  <iframe src=\"$PAGE\" style=\"width:100%;height:100vh;border:0\"></iframe>"
fi
echo "Logs: docker compose ${FILES[*]} logs -f app      Status: <page>/api/status"

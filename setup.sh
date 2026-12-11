#!/bin/bash
# HumanBoard setup wizard: asks a few questions and writes app/settings.toml (and app/secrets.env for the AI key).
#   bash setup.sh
# Run it again at any time to change the settings. To install and start HumanBoard on a server, use
#   sudo bash deploy/docker-server.sh        (it runs this wizard by itself the first time)
cd "$(dirname "$0")"
command -v python3 >/dev/null || { echo "python3 is missing: sudo apt install python3"; exit 1; }
python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' || {
  echo "Python 3.11 or newer is needed (Ubuntu 24.04 has it)."; exit 1; }
exec python3 app/tools/wizard.py "$@"

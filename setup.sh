#!/bin/bash
# HumanBoard setup wizard. On a fresh Ubuntu 24.04 server, from this folder:
#   sudo bash setup.sh                  asks a few questions, installs everything, starts the broadcast
#   bash setup.sh --settings-only       only asks the questions and writes app/settings.toml (any computer)
# Run it again at any time to change the settings.
cd "$(dirname "$0")"
command -v python3 >/dev/null || { echo "python3 is missing: sudo apt install python3"; exit 1; }
python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' || {
  echo "Python 3.11 or newer is needed (Ubuntu 24.04 has it)."; exit 1; }
exec python3 app/tools/wizard.py "$@"

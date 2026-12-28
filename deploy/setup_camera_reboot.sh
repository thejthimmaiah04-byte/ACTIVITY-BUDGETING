#!/usr/bin/env bash
# Optional: lets the Pi restart a stuck Tapo camera over the network.
# Installs the unofficial pytapo library in its own environment, so a problem
# with it cannot affect picture-taking. Test afterwards (this restarts cam1):
#   python3 ~/ethogrid/agent/capture_agent.py --config ~/ethogrid/cameras/cam1.json --reboot-camera
set -euo pipefail
cd "$HOME/ethogrid"
python3 -m venv tapo-venv
tapo-venv/bin/pip install --quiet "pytapo==3.4.46"
tapo-venv/bin/python -c "import pytapo" && echo "Installed. Now run the test shown at the top of this file."

#!/bin/bash
# Installs agent/tunnel.py as the program behind tunnel.service. Both cameras get new links, so
# the app shows them offline for a few minutes. Undo: copy ~/tunnel.py.bak back and restart.
set -euo pipefail
new="${1:-$HOME/ethogrid/agent/tunnel.py}"
python3 -m py_compile "$new"
[ -f "$HOME/tunnel.py.bak" ] || cp -p "$HOME/tunnel.py" "$HOME/tunnel.py.bak"
install -m 644 "$new" "$HOME/tunnel.py"
sudo systemctl restart tunnel.service
systemctl is-active tunnel.service

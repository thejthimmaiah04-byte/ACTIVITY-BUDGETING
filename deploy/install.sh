#!/usr/bin/env bash
# Installs the EthoGrid capture agents on the Pi. Safe to re-run.
# Legacy capture/capture2/capture3 services are stopped first (a Tapo camera
# allows one RTSP connection), checked, and restored if anything fails.
set -uo pipefail

ROOT="$HOME/ethogrid"
USER_NAME="$(id -un)"
LEGACY="capture capture2 capture3"
cd "$ROOT" || { echo "missing $ROOT"; exit 1; }

chmod 600 cameras/*.json 2>/dev/null || true
python3 -m py_compile agent/*.py || { echo "FAIL: agent code does not compile"; exit 1; }
for tool in ffmpeg rclone curl; do
  command -v "$tool" >/dev/null || { echo "FAIL: $tool is not installed"; exit 1; }
done
python3 -c "import flask, PIL" || { echo "FAIL: sudo apt install python3-flask python3-pil"; exit 1; }

restore_legacy() {
  echo "Restoring legacy services..."
  for s in capture2 capture3; do sudo systemctl start "$s" 2>/dev/null || true; done
}

echo "Stopping legacy services so the cameras are free..."
for s in $LEGACY; do sudo systemctl stop "$s" 2>/dev/null || true; done
sleep 5

for cfg in cameras/*.json; do
  [ -e "$cfg" ] || { echo "no camera configs in cameras/"; restore_legacy; exit 1; }
  case "$cfg" in *.example.json) continue;; esac
  echo "Checking $cfg ..."
  if ! python3 agent/capture_agent.py --config "$cfg" --check; then
    echo "FAIL: $cfg did not pass the pre-flight check"
    restore_legacy
    exit 1
  fi
done

sudo tee /etc/systemd/system/ethogrid@.service >/dev/null <<UNIT
[Unit]
Description=EthoGrid capture agent (%i)
After=network-online.target
Wants=network-online.target
# Never give up restarting
StartLimitIntervalSec=0

[Service]
User=$USER_NAME
WorkingDirectory=$ROOT
ExecStart=/usr/bin/python3 -u $ROOT/agent/capture_agent.py --config $ROOT/cameras/%i.json
Restart=always
RestartSec=10
# The agent reports every 15 s; if it hangs for 2 minutes systemd restarts it
WatchdogSec=120
NotifyAccess=main
TimeoutStopSec=15
NoNewPrivileges=true

[Install]
WantedBy=multi-user.target
UNIT

CONFIG_ARGS=""
for cfg in cameras/*.json; do
  case "$cfg" in *.example.json) continue;; esac
  CONFIG_ARGS="$CONFIG_ARGS --config $ROOT/$cfg"
done

sudo tee /etc/systemd/system/ethogrid-qa.service >/dev/null <<UNIT
[Unit]
Description=EthoGrid daily QA report

[Service]
Type=oneshot
User=$USER_NAME
ExecStart=/usr/bin/python3 -u $ROOT/agent/qa_report.py $CONFIG_ARGS
UNIT

sudo tee /etc/systemd/system/ethogrid-qa.timer >/dev/null <<UNIT
[Unit]
Description=Run the EthoGrid QA report every night

[Timer]
OnCalendar=*-*-* 00:20:00
Persistent=true

[Install]
WantedBy=timers.target
UNIT

# If the whole Pi hangs, its hardware watchdog restarts it
sudo mkdir -p /etc/systemd/system.conf.d
printf '[Manager]\nRuntimeWatchdogSec=14\n' | sudo tee /etc/systemd/system.conf.d/ethogrid-watchdog.conf >/dev/null
sudo systemctl daemon-reexec

sudo systemctl daemon-reload
for s in $LEGACY; do sudo systemctl disable "$s" 2>/dev/null || true; done
for cfg in cameras/*.json; do
  case "$cfg" in *.example.json) continue;; esac
  name="$(basename "$cfg" .json)"
  sudo systemctl enable ethogrid@"$name" >/dev/null
  sudo systemctl restart ethogrid@"$name"
done
sudo systemctl enable --now ethogrid-qa.timer >/dev/null

sleep 8
for cfg in cameras/*.json; do
  case "$cfg" in *.example.json) continue;; esac
  name="$(basename "$cfg" .json)"
  port="$(python3 -c "import json,sys; print(json.load(open('$cfg'))['port'])")"
  echo "--- $name (port $port): $(systemctl is-active ethogrid@"$name")"
  curl -s --max-time 5 "http://localhost:$port/health" | python3 -c "import json,sys; h=json.load(sys.stdin); print('status:', h['status'], '| frame age:', h['frame_age_sec'], '| version:', h['agent_version'], '| ntp:', h['ntp_synced'])" || echo "health endpoint not answering yet"
done
for cfg in cameras/*.json; do
  case "$cfg" in *.example.json) continue;; esac
  python3 -c "import json,sys; sys.exit(0 if json.load(open('$cfg')).get('alerts_url') else 1)" \
    || echo "WARNING: $cfg has no alerts_url. NO EMAILS WILL BE SENT. See docs/ALERTS.md"
done
echo "Done. Roll back with: bash $ROOT/deploy/rollback.sh"

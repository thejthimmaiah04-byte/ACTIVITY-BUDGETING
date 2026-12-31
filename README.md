# EthoGrid

Remote behavioural monitoring for the Liana Trust enclosures. A Raspberry Pi pulls two Tapo WiFi cameras per enclosure, saves a verified greyscale image every 5 minutes to Google Drive, and streams live video to a web app.

```
Tapo camera --RTSP--> Pi: capture_agent.py (one per camera)
                         |-- every 5 min on the clock: greyscale PNG + colour JPEG + sidecar JSON + QA row
                         |-- uploader: copy to Drive, verify hash, log to Sheet, then prune after 3 days
                         |-- /stream /snapshot /videos /health (Flask) --Cloudflare tunnel--> web app (GitHub Pages)
nightly: qa_report.py compares Drive against the 288 expected slots per camera
```

## What protects data quality

| Risk | Safeguard |
| --- | --- |
| Frozen or dead camera produces fake "captures" | Frames carry an age. Repeated, frozen or stale pictures are refused, by content, camera clock and sensor noise. The agent keeps trying within the slot and leaves an honest gap if it cannot get a new one. |
| Frozen feed marked "Live" in the app | The app reads each agent's `/health` and shows **Frozen** or **Offline**. |
| Upload silently corrupted | Each file is verified with `rclone check` (hash) before it counts as uploaded. Local copies are kept 3 more days. |
| Lost images unnoticed | Immediate email, step-by-step automatic repair, and a watcher outside the Pi. The nightly report counts only distinct valid images against 288 and gives the cause of every gap. |
| Bad frames (dark, blank, duplicate) | Per-image metrics and flags in the sidecar and QA log. Nothing saved is auto-deleted. |
| Cannot reproduce a result | Sidecar records version, hashes, frame age, rotation, clock sync. Colour original is kept. |
| Drifting capture times | Captures are aligned to the wall clock; the Pi's NTP state is reported. |
| Credentials in git | Camera passwords live only in `cameras/*.json` on the Pi (git-ignored). A test fails the build if one is committed. |

Details: [docs/ALERTS.md](docs/ALERTS.md), [docs/DATA_DICTIONARY.md](docs/DATA_DICTIONARY.md), [docs/PROTOCOL.md](docs/PROTOCOL.md), [docs/APPS_SCRIPT.md](docs/APPS_SCRIPT.md).

## Layout

| Path | Purpose |
| --- | --- |
| `index.html`, `alerts.js`, `manifest.json`, `sw.js`, `config.json` | The web app, its alert list and its enclosure list |
| `agent/capture_agent.py` | The capture agent (replaces the old `capture.py`, `capture2.py`, `capture3.py`) |
| `agent/qa.py` | Image-quality metrics and flags |
| `agent/guard.py`, `agent/clock_reader.py` | Decide whether a picture is new; read the camera's burned-in clock |
| `agent/faults.py`, `agent/alerts.py`, `agent/tapo_reboot.py` | Repair steps, emails, camera restart |
| `agent/video.py` | Records the 30 s clips saved in `V-02/<enclosure>/<date>/` |
| `agent/qa_report.py` | Nightly completeness report |
| `agent/audit_duplicates.py` | Lists repeated images already on Drive (changes nothing) |
| `watcher/Code.gs` | Google Apps Script that sends the emails and notices when the Pi goes silent |
| `cameras/*.example.json` | Per-camera config templates |
| `deploy/` | `deploy.ps1` (from Windows), `install.sh` and `rollback.sh` (on the Pi) |
| `tests/` | Automated tests |

## Setting up a camera

1. In the Tapo app create a Camera Account (Camera Settings, Advanced Settings). Reserve a fixed IP for the camera in the router.
2. Copy `cameras/cam1.example.json` to `%USERPROFILE%\ethogrid-config\cam1.json` and fill in `rtsp_url`, `gdrive_root` and `apps_script_url`. Do the same for `cam2`. These files are never committed.
3. Run `.\deploy\deploy.ps1`. It copies the agent and your configs to the Pi, stops the old services, checks each camera delivers a frame, installs `ethogrid@cam1` and `ethogrid@cam2` as services, and enables the nightly report. If any check fails the old services are restored.
4. To go back: `bash ~/ethogrid/deploy/rollback.sh` on the Pi.

Config keys: `enclosure`, `camera_id`, `rtsp_url`, `port`, `capture_dir`, `gdrive_root`, `apps_script_url`, `apps_script_secret`, `interval_sec` (300), `rotate_180` (true), `stale_after_sec` (10), `save_color_original` (true), `keep_local_days` (3), `alerts_url`, `alerts_secret`, `tapo_cloud_password`. The rest are listed in `DEFAULTS` in `agent/capture_agent.py`.

## Running the tests

```
pip install flask pillow pytest
python -m pytest tests -q
```

The suite runs the real agent against synthetic ffmpeg video (needs `ffmpeg` on the PATH): it covers silent hangs, frozen, dead, late, damaged and stale feeds, the repair steps, alert delivery, the watcher script (needs `node`), rotation, upload verification and retries, pruning, the health endpoint, the nightly report, `config.json`, and a scan for leaked credentials. It runs on every push (`.github/workflows/ci.yml`).

## Day-to-day

- **App shows "Frozen"**: the camera is connected but not sending new frames. The agent is already trying to repair it. If you get the urgent email, power-cycle the camera.
- **App shows "Offline"**: the agent cannot reach the camera. Check its IP and that nothing else holds its single RTSP connection. The agent reconnects by itself.
- **Warning mark beside "Last capture"**: hover it for the reason (feed problem, QA flag, or Pi clock not synced).
- **Agent logs**: `sudo journalctl -u ethogrid@cam1 -n 100 --no-pager`.
- **Health of a camera**: `curl localhost:8081/health` on the Pi.

## Known limits

- Cloudflare quick-tunnel URLs change when the tunnel restarts; `config.json` is updated by `agent/tunnel.py` on the Pi, which adds a commit each time. It also replaces a tunnel that Cloudflare has deleted (install with `deploy/install_tunnel.sh`). A permanent named tunnel would remove that.
- The repository is public. Apps Script URL and Drive folder ID are in its history, so protect the log endpoint as described in [docs/APPS_SCRIPT.md](docs/APPS_SCRIPT.md).
- Greyscale is derived from a lossy JPEG video frame, not a raw sensor image. Resolution and compression are set by the camera's stream.
- The web app itself has no automated browser test yet. It was exercised manually against live, frozen, offline and recovering feeds.

## Alerts in the app

The bell lists problems for 30 days: frozen or missing videos, frozen pictures, disconnected cameras, late uploads and lost connections. Problems that cost pictures or videos also sound an alarm every 20 seconds, for up to 10 minutes, until someone opens the bell or presses Silence. A frozen video is listed at once but sounds the alarm only if it is still failing after a minute (`WAIT` in `alerts.js`), because most are saved on a retry. The alarm works only while the app is running, and phones need one tap in the app before they allow sound. A closed app cannot sound an alarm; the emails in `docs/ALERTS.md` cover that.

From agent 2.5.0 each Pi service keeps its own alert history (`/alerts`), so the app also shows what happened while it was closed. With older agents the app lists only what it saw itself.

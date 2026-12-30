#!/usr/bin/env python3
"""EthoGrid capture agent: one process per camera.

Pulls an RTSP stream through a single ffmpeg connection (Tapo cameras allow only
one), saves a verified greyscale PNG plus the untouched colour frame every
INTERVAL seconds on the wall clock, uploads them to Google Drive, and serves the
live MJPEG stream and a /health endpoint for the web app.

A picture is saved only if it is new (guard.py). When none can be had, the agent
retries within the slot, repairs the connection step by step (faults.py), and
emails through the watcher (alerts.py). It never saves a substitute.

Usage: capture_agent.py --config cam1.json [--check | --test-alert | --reboot-camera]
"""
import argparse
import csv
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from urllib.parse import unquote, urlsplit

try:
    import fcntl
except ImportError:      # Windows: only used for tests, where one agent runs at a time
    fcntl = None

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import qa  # noqa: E402
from alerts import Watcher  # noqa: E402
from faults import FaultTracker  # noqa: E402
from guard import FrameGuard, clock_text  # noqa: E402
from state import StateStore, atomic_write  # noqa: E402
import video  # noqa: E402
from alert_log import AlertLog  # noqa: E402

AGENT_VERSION = "2.5.0"
VIDEO_NAME = re.compile(r"^[\w-]+-(\d{2})-(\d{2})-(\d{4}-\d{2}-\d{2})\.mp4$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def log(msg):
    print(f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {msg}", flush=True)


# ── Config ────────────────────────────────────────────────────────────────
class ConfigError(ValueError):
    pass


DEFAULTS = {
    "rtsp_url": None,
    "ffmpeg_input_args": None,
    "interval_sec": 300,
    "rotate_180": True,
    "stale_after_sec": 10,
    "watchdog_sec": 20,
    "retry_every_sec": 5,
    "retry_window_sec": None,       # how long to keep trying for one slot; default interval - 45
    "min_scene_change": 0.5,        # grey levels; see guard.py
    "max_clock_lag_sec": 30,        # picture further behind than this: reconnect to catch up
    "min_free_mb": 2000,
    "backlog_alert_min": 60,
    "alerts_url": "",
    "alerts_secret": "",
    "tapo_cloud_password": "",
    "camera_reboot_python": None,   # default: tapo-venv beside the agent folder
    "reconnect_delay_sec": 5,
    "jpeg_quality": 2,
    "stream_fps": 5,                # full-size JPEG; the Pi cannot make 10 a second for two cameras
    "save_color_original": True,
    "keep_local_days": 3,
    "apps_script_url": "",
    "apps_script_secret": "",
    "qa_dir": None,
    "upload_poll_sec": 30,
    "video_drive_root": "",         # Drive folder ID that holds video_folder; empty = no videos
    "video_folder": "V-02",
    "video_seconds": 30,
    "video_every_sec": 300,
    "video_buffer_dir": None,       # default: in memory (/dev/shm), to spare the SD card
}
REQUIRED = ("enclosure", "camera_id", "port", "capture_dir", "gdrive_root")


def load_config(source):
    cfg = dict(DEFAULTS)
    if isinstance(source, dict):
        cfg.update(source)
    else:
        with open(source, "r", encoding="utf-8") as f:
            cfg.update(json.load(f))
    missing = [k for k in REQUIRED if k not in cfg]
    if missing:
        raise ConfigError(f"missing config keys: {', '.join(missing)}")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", str(cfg["enclosure"])):
        raise ConfigError("enclosure may only contain letters, digits, '-' and '_'")
    if not re.fullmatch(r"[A-Za-z0-9_]+", str(cfg["camera_id"])):
        raise ConfigError("camera_id may only contain letters, digits and '_'")
    if not isinstance(cfg["port"], int) or not 1 <= cfg["port"] <= 65535:
        raise ConfigError("port must be an integer 1-65535")
    if not cfg["rtsp_url"] and not cfg["ffmpeg_input_args"]:
        raise ConfigError("set rtsp_url (or ffmpeg_input_args for tests)")
    if cfg["rtsp_url"] and not str(cfg["rtsp_url"]).startswith("rtsp://"):
        raise ConfigError("rtsp_url must start with rtsp://")
    if cfg["rtsp_url"] and re.search(r"USER:PASS|CAMERA_IP", cfg["rtsp_url"]):
        raise ConfigError("rtsp_url still contains placeholder values")
    for key, lo in (("interval_sec", 60), ("stale_after_sec", 1), ("watchdog_sec", 5),
                    ("reconnect_delay_sec", 1), ("upload_poll_sec", 1)):
        if not isinstance(cfg[key], (int, float)) or cfg[key] < lo:
            raise ConfigError(f"{key} must be a number >= {lo}")
    if not isinstance(cfg["keep_local_days"], (int, float)) or cfg["keep_local_days"] < 0:
        raise ConfigError("keep_local_days must be >= 0")
    if cfg["video_drive_root"]:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", str(cfg["video_drive_root"])):
            raise ConfigError("video_drive_root must be a Drive folder ID, not a link")
        if not re.fullmatch(r"[A-Za-z0-9_-]+", str(cfg["video_folder"])):
            raise ConfigError("video_folder may only contain letters, digits, '-' and '_'")
        if not 1 <= cfg["video_seconds"] <= cfg["video_every_sec"] / 2:
            raise ConfigError("video_seconds must be at least 1 and at most half of video_every_sec")
    if cfg["retry_window_sec"] is None:
        cfg["retry_window_sec"] = max(10, cfg["interval_sec"] - 45)
    if not 0 <= cfg["retry_window_sec"] < cfg["interval_sec"]:
        raise ConfigError("retry_window_sec must be shorter than interval_sec")
    if cfg["alerts_url"] and not str(cfg["alerts_url"]).startswith("https://"):
        raise ConfigError("alerts_url must start with https://")
    if cfg["alerts_url"] and not cfg["alerts_secret"]:
        raise ConfigError("alerts_url is set but alerts_secret is empty")
    if cfg["camera_reboot_python"] is None:
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        cfg["camera_reboot_python"] = os.path.join(root, "tapo-venv", "bin", "python")
    if cfg["video_buffer_dir"] is None:
        base = "/dev/shm" if os.path.isdir("/dev/shm") else os.path.join(cfg["capture_dir"], "_state")
        cfg["video_buffer_dir"] = os.path.join(base, f"ethogrid-{cfg['enclosure']}-{cfg['camera_id']}")
    if cfg["qa_dir"] is None:
        cfg["qa_dir"] = os.path.join(cfg["capture_dir"], "_qa")
    return cfg


# ── RTSP -> JPEG frame buffer ─────────────────────────────────────────────
DAMAGE_RE = re.compile(r"error while decoding|concealing|corrupt|invalid data|unavailable", re.I)
DAMAGE_HOLD_SEC = 6   # a decoding error stays visible until the next full picture


class RTSPBuffer:
    """Owns the only connection to the camera. Clears its frame when the
    connection drops so a dead feed can never be mistaken for a live one."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.frame = None
        self._mono = None
        self.cond = threading.Condition()
        self._proc = None
        self._proc_started = 0.0
        self._stop = threading.Event()
        self.restarts = 0
        self._damaged = None

    def command(self):
        c = self.cfg
        src = c["ffmpeg_input_args"] or ["-rtsp_transport", "tcp", "-i", c["rtsp_url"]]
        vf = f"fps={c['stream_fps']}" + (",hflip,vflip" if c["rotate_180"] else "")
        return ["ffmpeg", "-loglevel", "error", *src, "-vf", vf, "-f", "image2pipe",
                "-pix_fmt", "yuvj420p", "-vcodec", "mjpeg", "-q:v", str(c["jpeg_quality"]), "pipe:1",
                *(video.piece_args(c["video_buffer_dir"]) if c["video_drive_root"] else [])]

    def start(self):
        threading.Thread(target=self._reader, name="rtsp-reader", daemon=True).start()
        threading.Thread(target=self._watchdog, name="rtsp-watchdog", daemon=True).start()

    def stop(self):
        self._stop.set()
        proc = self._proc
        if proc and proc.poll() is None:
            proc.kill()

    def reconnect(self):
        """Drop the current connection; the reader opens a new one."""
        self._set_frame(None)
        proc = self._proc
        if proc and proc.poll() is None:
            proc.kill()

    def damaged(self):
        return self._damaged is not None and time.monotonic() - self._damaged < DAMAGE_HOLD_SEC

    def _read_errors(self, pipe):
        for line in iter(pipe.readline, b""):
            if DAMAGE_RE.search(line.decode("utf-8", "replace")):
                self._damaged = time.monotonic()
        pipe.close()

    def _set_frame(self, frame):
        with self.cond:
            self.frame = frame
            self._mono = time.monotonic() if frame is not None else None
            self.cond.notify_all()

    def _reader(self):
        while not self._stop.is_set():
            try:
                if self.cfg["video_drive_root"]:
                    os.makedirs(self.cfg["video_buffer_dir"], exist_ok=True)
                self._proc_started = time.monotonic()
                self._proc = subprocess.Popen(self.command(), stdout=subprocess.PIPE,
                                              stderr=subprocess.PIPE)
                threading.Thread(target=self._read_errors, args=(self._proc.stderr,), daemon=True).start()
                data, scanned = bytearray(), 0
                while True:
                    chunk = self._proc.stdout.read1(65536)
                    if not chunk:
                        break
                    data += chunk
                    while True:
                        s = data.find(b"\xff\xd8")
                        if s == -1:
                            del data[:-1]
                            break
                        e = data.find(b"\xff\xd9", max(s + 2, scanned))
                        if e == -1:
                            scanned = len(data) - 1   # never search the same bytes twice
                            break
                        self._set_frame(bytes(data[s:e + 2]))
                        del data[:e + 2]
                        scanned = 0
                self._proc.kill()
                self._proc.wait(timeout=10)
            except Exception as exc:
                log(f"[rtsp] stream error: {type(exc).__name__}")
            self._set_frame(None)
            self.restarts += 1
            self._stop.wait(self.cfg["reconnect_delay_sec"])

    def _watchdog(self):
        """Kill an ffmpeg that is alive but has produced nothing for a while."""
        while not self._stop.wait(min(5, self.cfg["watchdog_sec"] / 2)):
            proc = self._proc
            if not proc or proc.poll() is not None:
                continue
            last = self._mono if self._mono is not None else self._proc_started
            if time.monotonic() - last > self.cfg["watchdog_sec"]:
                log("[rtsp] no frames for a while, restarting ffmpeg")
                proc.kill()

    def latest(self):
        with self.cond:
            if self.frame is None:
                return None, None
            return self.frame, time.monotonic() - self._mono

    def status(self):
        frame, age = self.latest()
        if frame is None:
            return "offline"
        return "stale" if age > self.cfg["stale_after_sec"] else "ok"


class ScaledStreamBuffer:
    """Lower-resolution copy of the stream for slow connections."""

    def __init__(self, source, size, quality):
        from PIL import Image
        self._image = Image
        self.frame = None
        self.cond = threading.Condition()
        self.viewers = 0
        threading.Thread(target=self._run, args=(source, size, quality), daemon=True).start()

    def _run(self, source, size, quality):
        while True:
            with source.cond:
                source.cond.wait()
                raw = source.frame
            if raw is None or not self.viewers:   # resizing for nobody would slow the captures
                continue
            try:
                img = self._image.open(io.BytesIO(raw))
                img.thumbnail(size, self._image.LANCZOS)
                out = io.BytesIO()
                img.save(out, "JPEG", quality=quality)
                with self.cond:
                    self.frame = out.getvalue()
                    self.cond.notify_all()
            except Exception:
                pass


# ── Drive / Sheet helpers ─────────────────────────────────────────────────
class Rclone:
    """Thin rclone wrapper. verify() compares hashes with `rclone check`, so a
    local file is only ever deleted once Drive holds identical bytes."""

    def __init__(self, gdrive_root, remote="gdrive", runner=subprocess.run):
        self.root = gdrive_root
        self.remote = remote
        self.run = runner
        self._ready = set()      # folders known to exist

    def _common(self):
        return ["--drive-root-folder-id", self.root]

    def ensure_folder(self, remote_folder):
        """Create a folder while holding a lock shared by every agent on this Pi.
        Drive allows two folders with the same name, so two cameras creating the
        day's folder at the same moment would split the files between them."""
        if remote_folder in self._ready:
            return True
        with open(os.path.join(tempfile.gettempdir(), "ethogrid-drive.lock"), "a") as lock:
            if fcntl:
                fcntl.flock(lock, fcntl.LOCK_EX)     # released when the file closes
            r = self.run(["rclone", "mkdir", f"{self.remote}:{remote_folder}", *self._common()],
                         capture_output=True, timeout=60)
        if r.returncode == 0:
            self._ready.add(remote_folder)
        return r.returncode == 0

    def copy(self, local_path, remote_folder):
        try:
            if not self.ensure_folder(remote_folder):
                return False
            r = self.run(["rclone", "copy", local_path, f"{self.remote}:{remote_folder}",
                          *self._common(), "--no-update-modtime", "--retries", "2"],
                         capture_output=True, timeout=180)
            return r.returncode == 0
        except Exception:
            return False

    def verify(self, local_path, remote_folder):
        try:
            r = self.run(["rclone", "check", os.path.dirname(local_path),
                          f"{self.remote}:{remote_folder}", *self._common(), "--one-way",
                          "--include", os.path.basename(local_path)],
                         capture_output=True, timeout=120)
            return r.returncode == 0
        except Exception:
            return False

    def file_id(self, remote_folder, filename):
        try:
            r = self.run(["rclone", "lsjson", f"{self.remote}:{remote_folder}", *self._common(),
                          "--files-only", "--include", filename],
                         capture_output=True, text=True, timeout=60)
            for item in json.loads(r.stdout or "[]"):
                if item.get("Name") == filename:
                    return item.get("ID", "")
        except Exception:
            pass
        return ""


class SheetLogger:
    def __init__(self, url, secret="", runner=subprocess.run):
        self.url = url
        self.secret = secret
        self.run = runner

    def log(self, payload):
        if not self.url:
            return True
        body = dict(payload)
        if self.secret:
            body["secret"] = self.secret
        try:
            r = self.run(["curl", "-s", "-L", "--max-time", "30", "-H", "Content-Type: application/json",
                          "-d", "@-", "-w", "\n%{http_code}", self.url],
                         input=json.dumps(body), capture_output=True, text=True, timeout=45)
            out = (r.stdout or "").rsplit("\n", 1)
            code = out[-1].strip() if out else ""
            if r.returncode != 0 or code != "200":
                return False
            try:
                reply = json.loads(out[0]) if len(out) > 1 else {}
                if isinstance(reply, dict) and reply.get("ok") is False:
                    return False
            except ValueError:
                pass
            return True
        except Exception:
            return False


# ── Agent ─────────────────────────────────────────────────────────────────
def next_boundary(now_epoch, interval):
    return (int(now_epoch) // int(interval) + 1) * int(interval)


class Agent:
    QA_HEADER = ["time_local", "slot_epoch", "status", "flags", "severity", "frame_age_s", "mean",
                 "std", "dhash", "raw_sha256", "png_bytes", "width", "height", "filename",
                 "taken_local", "camera_clock", "clock_lag_s", "scene_change"]

    def __init__(self, cfg, remote=None, sheet=None, watcher=None, video_remote=None):
        self.cfg = cfg
        self.buffer = RTSPBuffer(cfg)
        self.remote = remote or Rclone(cfg["gdrive_root"])
        self.sheet = sheet or SheetLogger(cfg["apps_script_url"], cfg["apps_script_secret"])
        self.video_remote = video_remote or Rclone(cfg["video_drive_root"])
        self.video_dir = os.path.join(cfg["capture_dir"], "_video")
        self.video = {"saved": 0, "lost": 0, "lost_in_a_row": 0, "pending_uploads": 0, "last": None, "last_error": ""}
        self.video_event = threading.Event()
        self.lock = threading.Lock()
        self.state_dir = os.path.join(cfg["capture_dir"], "_state")
        self.store = StateStore(os.path.join(self.state_dir, "state.json"))
        self.alert_log = AlertLog(os.path.join(self.state_dir, "alerts.json"))
        self.guard = FrameGuard(self.store, self.state_dir, cfg["rotate_180"], cfg["min_scene_change"])
        self.faults = FaultTracker(self.store)
        self.watcher = watcher or Watcher(cfg["alerts_url"], cfg["alerts_secret"],
                                          os.path.join(self.state_dir, "outbox"))
        self.prev = None
        self.last_problem = None
        self.clock_ready = False
        self.beats = {}
        self.exit_process = os._exit
        self.under_systemd = bool(os.environ.get("INVOCATION_ID"))
        self.started = time.time()
        self.counters = {"saved": 0, "skipped_stale": 0, "skipped_no_frame": 0, "errors": 0,
                         "flagged": 0, "upload_failed": 0, "retries": 0, "lost_slots": 0}
        self.last_capture = None
        self.pending_uploads = 0
        self.ntp_synced = None
        self._csv_pushed = {}
        self.stop_event = threading.Event()
        self.upload_event = threading.Event()
        os.makedirs(cfg["capture_dir"], exist_ok=True)
        os.makedirs(cfg["qa_dir"], exist_ok=True)

    # -- naming ---------------------------------------------------------
    def base_name(self, local_dt):
        return (f"{self.cfg['enclosure']}-{self.cfg['camera_id']}-"
                f"{local_dt.strftime('%H-%M')}-{local_dt.strftime('%Y-%m-%d')}")

    # -- capture --------------------------------------------------------
    def _qa_row(self, local_dt, slot, status, flags, sev, age, metrics, raw_sha, png_bytes, filename,
                taken=None, verdict=None):
        path = os.path.join(self.cfg["qa_dir"], f"{self.cfg['enclosure']}-{self.cfg['camera_id']}-"
                                                f"{local_dt.strftime('%Y-%m-%d')}.csv")
        metrics = metrics or {}
        row = [local_dt.isoformat(timespec="seconds"), int(slot), status, "|".join(flags), sev,
               "" if age is None else round(age, 2), metrics.get("mean", ""), metrics.get("std", ""),
               metrics.get("dhash", ""), (raw_sha or "")[:16], png_bytes or "", metrics.get("width", ""),
               metrics.get("height", ""), filename,
               taken.isoformat(timespec="seconds") if taken else "",
               (clock_text(verdict.clock) or "") if verdict else "",
               verdict.lag if verdict and verdict.lag is not None else "",
               verdict.change if verdict and verdict.change is not None else ""]
        with self.lock:
            new = not os.path.exists(path)
            with open(path, "a", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                if new:
                    w.writerow(self.QA_HEADER)
                w.writerow(row)

    def _skip(self, local_dt, slot, status, age, base, metrics=None, raw_sha=None, verdict=None):
        """Record an attempt that saved nothing. Repeats within a slot are logged once."""
        problem = (int(slot), status)
        if problem != self.last_problem:
            self.last_problem = problem
            self.counters[status] = self.counters.get(status, 0) + 1
            self.last_capture = {"slot_epoch": int(slot), "time_local": local_dt.isoformat(timespec="seconds"),
                                 "status": status, "flags": [], "severity": "fail", "filename": None}
            try:
                self._qa_row(local_dt, slot, status, [], "fail", age, metrics, raw_sha, None, base + ".png",
                             verdict=verdict)
            except OSError as exc:       # a full SD card must not stop the retries
                log(f"[capture] QA log not written: {type(exc).__name__}")
            log(f"[capture] {base}: {status} (frame age {None if age is None else round(age, 1)}s), nothing saved")
        return None

    def capture_once(self, slot_epoch=None, tolerate=True):
        """One attempt. Saves a new picture and returns its record, or returns None.

        A late or damaged picture is still a real picture: with tolerate=False it is
        refused so the caller can try for a better one, otherwise saved and flagged.
        """
        slot = time.time() if slot_epoch is None else slot_epoch
        local_dt = datetime.fromtimestamp(slot).astimezone()
        date_str = local_dt.strftime("%Y-%m-%d")
        base = self.base_name(local_dt)
        if os.path.exists(os.path.join(self.cfg["capture_dir"], date_str, base + ".png")):
            self.last_problem = (int(slot), "already_saved")   # never overwrite a picture
            return None
        damaged = self.buffer.damaged()
        frame, age = self.buffer.latest()
        if frame is None:
            return self._skip(local_dt, slot, "skipped_no_frame", age, base)
        if age > self.cfg["stale_after_sec"]:
            return self._skip(local_dt, slot, "skipped_stale", age, base)
        try:
            from PIL import Image
            now = time.time() - age
            taken = datetime.fromtimestamp(now).astimezone()
            color = Image.open(io.BytesIO(frame))
            color.load()
            gray = color.convert("L")
            metrics = qa.compute_metrics(gray)
            raw_sha = qa.sha256_bytes(frame)
            verdict = self.guard.check(gray, raw_sha, metrics, now)
            if verdict.reject:
                return self._skip(local_dt, slot, "rejected_" + verdict.reject, age, base, metrics, raw_sha, verdict)
            offset = self.store.get("clock_offset", 0)
            late = verdict.lag is not None and verdict.lag > self.cfg["max_clock_lag_sec"]
            if not tolerate:
                if damaged:
                    return self._skip(local_dt, slot, "retry_damaged", age, base, metrics, raw_sha, verdict)
                if late and verdict.lag > offset + self.cfg["max_clock_lag_sec"]:
                    return self._skip(local_dt, slot, "retry_late", age, base, metrics, raw_sha, verdict)
            flags = qa.evaluate(metrics, raw_sha, len(frame), self.prev)
            flags += [name for name, on in (("late_picture", late), ("damaged_picture", damaged),
                                            ("clock_unsynced", self.ntp_synced is False)) if on]
            sev = qa.severity(flags)

            day_dir = os.path.join(self.cfg["capture_dir"], date_str)
            os.makedirs(day_dir, exist_ok=True)
            orig_name = None
            if self.cfg["save_color_original"]:
                os.makedirs(os.path.join(day_dir, "originals"), exist_ok=True)
                orig_name = base + ".jpg"
                atomic_write(os.path.join(day_dir, "originals", orig_name), frame)
            png_buf = io.BytesIO()
            gray.save(png_buf, "PNG", compress_level=6, optimize=True)
            png_bytes = png_buf.getvalue()
            sidecar = {
                "filename": base + ".png",
                "original": orig_name,
                "enclosure": self.cfg["enclosure"],
                "camera_id": self.cfg["camera_id"],
                "captured_local": local_dt.isoformat(timespec="seconds"),
                "captured_utc": datetime.fromtimestamp(slot, timezone.utc).isoformat(timespec="seconds"),
                "slot_epoch": int(slot),
                "interval_sec": self.cfg["interval_sec"],
                "taken_local": taken.isoformat(timespec="seconds"),
                "slot_delay_sec": round(now - slot, 1),
                "camera_clock": clock_text(verdict.clock),
                "clock_lag_sec": verdict.lag,
                "scene_change": verdict.change,
                "frame_age_sec": round(age, 3),
                "width": metrics["width"], "height": metrics["height"],
                "rotation_deg": 180 if self.cfg["rotate_180"] else 0,
                "colour": "greyscale_png_from_colour_jpeg",
                "png_sha256": qa.sha256_bytes(png_bytes),
                "original_sha256": raw_sha,
                "metrics": {k: metrics[k] for k in ("mean", "std", "dhash")},
                "flags": flags, "severity": sev,
                "agent_version": AGENT_VERSION,
                "ntp_synced": self.ntp_synced,
            }
            atomic_write(os.path.join(day_dir, base + ".json"),
                               json.dumps(sidecar, indent=2).encode("utf-8"))
            atomic_write(os.path.join(day_dir, base + ".png"), png_bytes)  # last: triggers upload

            missed = self._missed_before(slot)
            self.prev = {"raw_sha": raw_sha, "dhash": metrics["dhash"]}
            self.guard.accept(frame, gray, raw_sha, verdict, slot, now)
            # What is left after a reconnect is the camera's own clock error, not delay. The
            # offset only rises that way, so a delay that grows slowly is still noticed.
            if verdict.lag is not None:
                risen = verdict.lag > offset + self.cfg["max_clock_lag_sec"]
                offset = verdict.lag if risen else min(offset, max(0, verdict.lag))
            self.store.update(clock_offset=offset,
                              bad_run=self.store.get("bad_run", 0) + 1 if sev == "fail" else 0)
            self.last_problem = None
            self._report_recovery(slot, missed)
            self.counters["saved"] += 1
            if flags:
                self.counters["flagged"] += 1
            self.last_capture = {"slot_epoch": int(slot), "time_local": local_dt.isoformat(timespec="seconds"),
                                 "status": "saved", "flags": flags, "severity": sev, "filename": base + ".png"}
            self._qa_row(local_dt, slot, "saved", flags, sev, age, metrics, raw_sha, len(png_bytes), base + ".png",
                         taken, verdict)
            log(f"[capture] {base}.png saved ({metrics['width']}x{metrics['height']}) flags={flags or 'none'}")
            self.pending_uploads += 1
            self.upload_event.set()
            return sidecar
        except Exception as exc:
            if (int(slot), "error") != self.last_problem:
                log(f"[capture] {base}: error {type(exc).__name__}: {exc}")
                self.counters["errors"] += 1
            return self._skip(local_dt, slot, "error", age, base)

    REASONS = {
        "skipped_no_frame": "the camera is not connected", "skipped_stale": "the camera stopped sending pictures",
        "rejected_duplicate_frame": "the camera is repeating the same picture (duplicate)",
        "rejected_clock_stopped": "the camera is repeating the same picture (its clock has stopped)",
        "rejected_frozen_picture": "the picture is frozen although the camera clock is running",
        "error": "the picture could not be processed or written to the SD card",
        "stale": "the camera stopped sending pictures", "offline": "the camera is not connected",
    }

    def capture_slot(self, slot):
        """Keep trying for one slot until a new picture is saved or time runs out."""
        left = slot + self.cfg["retry_window_sec"] - time.time()
        if left < 0:     # the Pi paused or its clock jumped: never file a late picture under an old slot
            self.counters["lost_slots"] += 1
            log(f"[capture] slot {int(slot)} lost: its time had already passed")
            return None
        end = time.monotonic() + left
        started = time.monotonic()
        reconnected = False
        while not self.stop_event.is_set():
            self._beat("scheduler")
            sidecar = self.capture_once(slot, tolerate=time.monotonic() - started > 60 or time.monotonic() >= end)
            status = self.last_problem[1] if self.last_problem else None
            if sidecar or status == "already_saved":
                return sidecar
            if status == "retry_late" and not reconnected:
                reconnected = True
                log("[capture] picture is running late, reconnecting to catch up")
                self.buffer.reconnect()
            elif status and not status.startswith("retry_"):
                self.faults.fail(time.time(), status)
            if time.monotonic() >= end:
                break
            self.counters["retries"] += 1
            self.stop_event.wait(self.cfg["retry_every_sec"])
        if not self.stop_event.is_set():
            self.counters["lost_slots"] += 1
            self.faults.lost_slot()
            log(f"[capture] slot {int(slot)} lost: no new picture could be taken")
        return None

    # -- alerts and repair ----------------------------------------------
    @property
    def who(self):
        return f"{self.cfg['enclosure']} {self.cfg['camera_id']}"

    @staticmethod
    def _clock(epoch):
        return datetime.fromtimestamp(epoch).strftime("%d %b %Y %H:%M") if epoch else "none yet"

    def alert(self, subject, lines, urgent=False):
        log(f"[alert] {subject}")
        if self.watcher.configured:
            self.watcher.queue({"enclosure": self.cfg["enclosure"], "camera_id": self.cfg["camera_id"],
                                "subject": f"[EthoGrid] {self.who}: {subject}", "urgent": urgent,
                                "body": "\n".join([*lines, "", f"Sent by the Raspberry Pi at {self._clock(time.time())}."])})

    def _missed_before(self, slot):
        last = self.store.get("last_saved_slot")
        if last is None or slot <= last:
            return 0
        return max(0, round((slot - last) / self.cfg["interval_sec"]) - 1)

    def _report_recovery(self, slot, missed):
        """Called after every save. Also catches gaps left by a power cut."""
        fault = self.faults.recovered()
        if missed or (fault and "email" in fault["done"]):
            step = self.cfg["interval_sec"]
            lines = ["New pictures are being saved again."]
            if missed:
                lines.append(f"Missing pictures: {missed}, from {self._clock(slot - missed * step)} "
                             f"to {self._clock(slot - step)}. Nothing was saved in their place.")
            lines.append("Cause: " + (self.REASONS.get(fault["reason"], fault["reason"]) if fault
                                      else "the Raspberry Pi or its service was not running") + ".")
            self.alert("working again" + (f", {missed} pictures missing" if missed else ""), lines)

    def _fault_lines(self, now):
        f = self.faults.fault
        last = self.store.get("last_saved_slot")
        lines = [f"Problem: {self.REASONS.get(f['reason'], f['reason'])}.",
                 f"Since: {self._clock(f['since'])} ({int((now - f['since']) // 60)} minutes).",
                 f"Last good picture: {self._clock(last)}.",
                 f"Pictures lost so far: {f['lost']}. No duplicates are being saved."]
        return lines + f["notes"]

    CHECKS = ["", "What to check, in order:", "1. Is the camera's light on? If not, check its plug and power.",
              "2. Does the live view work in the Tapo app? If not, check the Wi-Fi router.",
              "3. Unplug the camera, wait 10 seconds, and plug it in again.",
              "4. If both cameras are down, check the Raspberry Pi's power and network."]

    def repair(self, now=None):
        """Carry out whatever repair steps are due."""
        now = time.time() if now is None else now
        for step in self.faults.due(now):
            log(f"[repair] {step}")
            if step == "reconnect":
                self.buffer.reconnect()
            elif step == "email":
                self.alert("no new pictures", [*self._fault_lines(now), "",
                           "The Pi is trying to repair this itself. You will get another email either way.",
                           *self.CHECKS])
            elif step == "restart_service":
                if self.under_systemd:
                    self.exit_process(75)     # systemd starts a clean copy; the fault is kept on disk
            elif step in ("reboot_camera", "reboot_camera_again"):
                self.faults.note(f"Camera restart over Wi-Fi at {datetime.now().strftime('%H:%M')}: {self.reboot_camera()}.")
            elif step == "urgent":
                self.alert("URGENT, please check by hand", [*self._fault_lines(now),
                           "Automatic repair has not worked.", *self.CHECKS], urgent=True)
            elif step == "reminder":
                self.alert("still no new pictures", [*self._fault_lines(now), *self.CHECKS], urgent=True)

    def reboot_camera(self):
        python = self.cfg["camera_reboot_python"]
        if not os.path.exists(python):
            return "not set up"
        url = urlsplit(self.cfg["rtsp_url"] or "")
        try:
            r = subprocess.run([python, os.path.join(os.path.dirname(os.path.abspath(__file__)), "tapo_reboot.py")],
                               input=json.dumps({"host": url.hostname, "user": unquote(url.username or ""),
                                                 "password": unquote(url.password or ""),
                                                 "cloud_password": self.cfg["tapo_cloud_password"]}),
                               capture_output=True, text=True, timeout=45)
            return (r.stdout.strip().splitlines() or ["failed"])[-1]
        except subprocess.TimeoutExpired:
            return "the camera did not answer"
        except Exception as exc:
            return f"failed ({type(exc).__name__})"

    def oldest_upload_age(self):
        oldest = None
        for _, date_dir in self._day_dirs():
            names = set(os.listdir(date_dir))
            for n in names:
                if n.endswith(".png") and n[:-4] + ".uploaded" not in names:
                    t = os.path.getmtime(os.path.join(date_dir, n))
                    oldest = t if oldest is None else min(oldest, t)
        return 0 if oldest is None else time.time() - oldest

    FAULT_TITLES = {"offline": "Camera disconnected", "frozen": "Picture frozen", "error": "Pictures cannot be saved"}

    def log_fault(self):
        """Keep the app's alert list in step with the current fault."""
        f = self.faults.fault
        kind = None
        if f:
            kind = {"offline": "offline", "skipped_no_frame": "offline", "error": "error"}.get(f["reason"], "frozen")
            reason = self.REASONS.get(f["reason"], f["reason"])
            lost = f" Pictures lost so far: {f['lost']}." if f["lost"] else ""
            self.alert_log.begin(kind, self.FAULT_TITLES[kind], reason[0].upper() + reason[1:] + "." + lost)
        self.alert_log.end(*[k for k in self.FAULT_TITLES if k != kind])

    def check_conditions(self):
        """Problems that will cost pictures later if nobody acts. One email each, then daily."""
        free_mb = shutil.disk_usage(self.cfg["capture_dir"]).free // 2**20
        backlog = self.oldest_upload_age() / 60
        lag = self.store.get("clock_offset", 0)
        now = time.time()
        if self.ntp_synced is not False:
            self._unsynced_since = None
        elif getattr(self, "_unsynced_since", None) is None:
            self._unsynced_since = now
        checks = {
            "disk": (free_mb < self.cfg["min_free_mb"], "SD card nearly full", f"Only {free_mb} MB is free on the Raspberry Pi."),
            "clock": (bool(self._unsynced_since) and now - self._unsynced_since > 1800, "Pi clock not synchronised",
                      "The Raspberry Pi has not been able to set its clock for 30 minutes, so picture times may be wrong. Check the internet connection."),
            "backlog": (backlog > self.cfg["backlog_alert_min"], "uploads are behind",
                        f"The oldest picture has waited {int(backlog)} minutes to reach Google Drive. It is safe on the Pi. Check the internet connection and Drive storage."),
            "late": (lag > self.cfg["max_clock_lag_sec"], "camera clock is behind",
                     f"The clock in the picture is {int(lag)} seconds behind the Pi even after reconnecting. Check the time setting in the Tapo app."),
            "blank": (self.store.get("bad_run", 0) >= 3, "pictures are blank",
                      "The last three pictures or more are blank or nearly empty. Check the lens and the infrared light."),
            "video": (self.video["lost_in_a_row"] >= 3, "videos are not being recorded",
                      f"The last {self.video['lost_in_a_row']} videos could not be recorded. Reason: {self.video['last_error']}."),
        }
        active = dict(self.store.get("conditions", {}))
        before = dict(active)
        for key, (bad, title, text) in checks.items():
            if key != "video":          # record_slot reports those at once
                if bad:
                    self.alert_log.begin(key, title[0].upper() + title[1:], text, "warning")
                else:
                    self.alert_log.end(key)
            if bad and now - active.get(key, 0) >= 86400:
                active[key] = now
                self.alert(title, [text])
            elif not bad and active.pop(key, None):
                self.alert(f"resolved: {title}", ["This problem has cleared."])
        if active != before:
            self.store.update(conditions=active)

    def heartbeat(self):
        f = self.faults.fault
        return {"type": "heartbeat", "enclosure": self.cfg["enclosure"], "camera_id": self.cfg["camera_id"],
                "interval_sec": self.cfg["interval_sec"], "last_saved_slot": self.store.get("last_saved_slot"),
                "problem": self.REASONS.get(f["reason"], f["reason"]) if f else "",
                "pending_uploads": self.pending_uploads, "agent_version": AGENT_VERSION,
                "video_on": bool(self.cfg["video_drive_root"]), "last_video_slot": self.store.get("last_video_slot"),
                "pending_videos": self.video["pending_uploads"]}

    # -- upload ---------------------------------------------------------
    def _day_dirs(self):
        root = self.cfg["capture_dir"]
        for name in sorted(os.listdir(root)):
            path = os.path.join(root, name)
            if DATE_RE.match(name) and os.path.isdir(path):
                yield name, path

    def _timestamp_for(self, date_dir, date_str, base):
        try:
            with open(os.path.join(date_dir, base + ".json"), encoding="utf-8") as f:
                return json.load(f)["captured_local"][:16].replace("T", " ")
        except Exception:
            m = re.search(r"-(\d{2})-(\d{2})-\d{4}-\d{2}-\d{2}$", base)
            return f"{date_str} {m.group(1)}:{m.group(2)}" if m else date_str

    def _upload_base(self, date_str, date_dir, base):
        folder = f"images/{self.cfg['enclosure']}/{date_str}"
        parts = [(os.path.join(date_dir, base + ".png"), folder)]
        side = os.path.join(date_dir, base + ".json")
        if os.path.exists(side):
            parts.append((side, folder + "/meta"))
        orig = os.path.join(date_dir, "originals", base + ".jpg")
        if os.path.exists(orig):
            parts.append((orig, folder + "/originals"))
        for path, remote_folder in parts:
            if not (self.remote.copy(path, remote_folder) and self.remote.verify(path, remote_folder)):
                self.counters["upload_failed"] += 1
                log(f"[upload] {os.path.basename(path)} not verified on Drive, keeping local copy")
                return False
        return True

    def _touch(self, path):
        with open(path, "w", encoding="utf-8") as f:
            f.write(datetime.now().isoformat(timespec="seconds"))

    def upload_pending(self):
        pending = 0
        for date_str, date_dir in self._day_dirs():
            for name in sorted(os.listdir(date_dir)):
                if not name.endswith(".png"):
                    continue
                base = name[:-4]
                uploaded = os.path.join(date_dir, base + ".uploaded")
                logged = os.path.join(date_dir, base + ".logged")
                if not os.path.exists(uploaded):
                    if not self._upload_base(date_str, date_dir, base):
                        pending += 1
                        continue
                    self._touch(uploaded)
                    log(f"[upload] {name} verified on Drive")
                if not os.path.exists(logged):
                    folder = f"images/{self.cfg['enclosure']}/{date_str}"
                    ok = self.sheet.log({
                        "timestamp": self._timestamp_for(date_dir, date_str, base),
                        "filename": name,
                        "file_url": self._drive_url(folder, name),
                        "enclosure": self.cfg["enclosure"],
                        "camera_id": self.cfg["camera_id"],
                    })
                    if ok:
                        self._touch(logged)
                    else:
                        log(f"[upload] sheet log failed for {name}, will retry")
        self.pending_uploads = pending
        return pending

    def _drive_url(self, folder, name):
        fid = self.remote.file_id(folder, name)
        return f"https://drive.google.com/file/d/{fid}/view" if fid else ""

    def prune(self):
        cutoff = time.time() - self.cfg["keep_local_days"] * 86400
        for date_str, date_dir in self._day_dirs():
            for name in sorted(os.listdir(date_dir)):
                if not name.endswith(".uploaded"):
                    continue
                base = name[:-9]
                marker = os.path.join(date_dir, name)
                if not os.path.exists(os.path.join(date_dir, base + ".logged")):
                    continue
                if os.path.getmtime(marker) > cutoff:
                    continue
                for victim in (base + ".png", base + ".json", base + ".uploaded", base + ".logged",
                               os.path.join("originals", base + ".jpg")):
                    try:
                        os.remove(os.path.join(date_dir, victim))
                    except FileNotFoundError:
                        pass
            if date_str == datetime.now().strftime("%Y-%m-%d"):
                continue  # never remove today's folder while captures may be writing into it
            for sub in (os.path.join(date_dir, "originals"), date_dir):
                try:
                    os.rmdir(sub)
                except OSError:
                    pass

    def push_qa_csv(self):
        """Best-effort copy of today's and yesterday's QA log, only when it changed."""
        prefix = f"{self.cfg['enclosure']}-{self.cfg['camera_id']}-"
        recent = {datetime.fromtimestamp(time.time() - d * 86400).strftime("%Y-%m-%d") for d in (0, 1)}
        for name in os.listdir(self.cfg["qa_dir"]):
            m = re.search(r"(\d{4}-\d{2}-\d{2})\.csv$", name)
            if not (m and name.startswith(prefix) and m.group(1) in recent):
                continue
            path = os.path.join(self.cfg["qa_dir"], name)
            mtime = os.path.getmtime(path)
            if self._csv_pushed.get(name) == mtime:
                continue
            if self.remote.copy(path, f"images/{self.cfg['enclosure']}/{m.group(1)}/qa"):
                self._csv_pushed[name] = mtime

    # -- video ----------------------------------------------------------
    def record_slot(self, slot):
        """One clip for this slot. Tries again while the slot lasts; a clip that fails is not kept."""
        dt = datetime.fromtimestamp(slot)
        path = os.path.join(self.video_dir, dt.strftime("%Y-%m-%d"), self.base_name(dt) + ".mp4")
        seconds, error = self.cfg["video_seconds"], ""
        while not self.stop_event.is_set():
            free_mb = shutil.disk_usage(self.cfg["capture_dir"]).free // 2**20
            if free_mb < 2 * self.cfg["min_free_mb"]:
                error = "too little space on the SD card; keeping it for pictures"
                break
            try:
                video.record_clip(self.buffer, self.cfg["video_buffer_dir"], path, seconds,
                                  rotate=self.cfg["rotate_180"], stop=self.stop_event)
                self.video.update(saved=self.video["saved"] + 1, lost_in_a_row=0, last=os.path.basename(path))
                self.store.update(last_video_slot=int(slot))
                self.alert_log.end("video")
                log(f"[video] {os.path.basename(path)} saved ({os.path.getsize(path) // 1024} KB)")
                self.video_event.set()
                return path
            except video.ClipError as exc:
                error = str(exc)
                log(f"[video] trying again: {error}")
                if "frozen" in error:
                    self.alert_log.begin("video", "Video frozen", f"The {dt.strftime('%H:%M')} video was stopped because {error}. Trying again.")
            if time.time() + 30 + seconds > slot + self.cfg["video_every_sec"]:
                break
            self.stop_event.wait(10)
        if not self.stop_event.is_set():
            self.video.update(lost=self.video["lost"] + 1, lost_in_a_row=self.video["lost_in_a_row"] + 1,
                              last_error=error)
            log(f"[video] no clip for {dt.strftime('%H:%M')}: {error}")
            self.alert_log.begin("video", "Video frozen" if "frozen" in error else "Video not recorded",
                                 f"There is no video for {dt.strftime('%H:%M')}: {error}.")
        return None

    def recent_videos(self, limit=24):
        """Finished clips still on the Pi, newest first."""
        found = []
        for day in sorted(os.listdir(self.video_dir), reverse=True) if os.path.isdir(self.video_dir) else []:
            folder = os.path.join(self.video_dir, day)
            for name in os.listdir(folder) if os.path.isdir(folder) else []:
                m = VIDEO_NAME.match(name)
                if m:
                    t = datetime.strptime("-".join(m.groups()), "%H-%M-%Y-%m-%d")
                    found.append({"name": name, "slot_epoch": int(t.timestamp())})
            if len(found) >= limit:
                break
        return sorted(found, key=lambda v: v["slot_epoch"], reverse=True)[:limit]

    def _video_row(self, path, folder):
        name = os.path.basename(path)
        hh, mm, date = re.search(r"-(\d{2})-(\d{2})-(\d{4}-\d{2}-\d{2})\.mp4$", name).groups()
        times = video.packet_times(path)
        return {"type": "video", "enclosure": self.cfg["enclosure"], "camera_id": self.cfg["camera_id"],
                "timestamp": f"{date} {hh}:{mm}", "filename": name,
                "file_id": self.video_remote.file_id(folder, name),
                "seconds": round(times[-1] - times[0]) if times else 0,
                "size_mb": round(os.path.getsize(path) / 1e6, 1)}

    def upload_videos(self):
        """V-02/<enclosure>/<date>/<clip>.mp4, checked by hash, then kept here for keep_local_days."""
        pending, cutoff = 0, time.time() - self.cfg["keep_local_days"] * 86400
        for date_str in sorted(os.listdir(self.video_dir)) if os.path.isdir(self.video_dir) else []:
            day = os.path.join(self.video_dir, date_str)
            if not (DATE_RE.match(date_str) and os.path.isdir(day)):
                continue
            folder = f"{self.cfg['video_folder']}/{self.cfg['enclosure']}/{date_str}"
            for name in sorted(n for n in os.listdir(day) if n.endswith(".mp4")):
                path = os.path.join(day, name)
                marker = path[:-4] + ".uploaded"
                if not os.path.exists(marker):
                    if self.video_remote.copy(path, folder) and self.video_remote.verify(path, folder):
                        self._touch(marker)
                        log(f"[video] {name} verified on Drive")
                    else:
                        pending += 1
                        log(f"[video] {name} not verified on Drive, keeping local copy")
                        continue
                logged = path[:-4] + ".logged"
                if self.watcher.configured and not os.path.exists(logged):
                    if self.watcher.post(self._video_row(path, folder)):
                        self._touch(logged)
                    else:
                        log(f"[video] sheet row for {name} not accepted, will retry")
                if os.path.getmtime(marker) <= cutoff:
                    for victim in (path, marker, logged):
                        if os.path.exists(victim):
                            os.remove(victim)
            if date_str != datetime.now().strftime("%Y-%m-%d") and not os.listdir(day):
                os.rmdir(day)
        self.video["pending_uploads"] = pending
        return pending

    # -- status ---------------------------------------------------------
    def check_ntp(self):
        try:
            r = subprocess.run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
                               capture_output=True, text=True, timeout=5)
            self.ntp_synced = {"yes": True, "no": False}.get(r.stdout.strip())
        except Exception:
            self.ntp_synced = None

    def health(self):
        frame, age = self.buffer.latest()
        now = time.time()
        return {
            "status": self.buffer.status(),
            "frame_age_sec": None if age is None else round(age, 2),
            "frame_epoch": None if age is None else round(now - age, 2),
            "stale_after_sec": self.cfg["stale_after_sec"],
            "enclosure": self.cfg["enclosure"],
            "camera_id": self.cfg["camera_id"],
            "agent_version": AGENT_VERSION,
            "interval_sec": self.cfg["interval_sec"],
            "next_capture_epoch": next_boundary(now, self.cfg["interval_sec"]),
            "server_time_epoch": round(now, 2),
            "last_capture": self.last_capture,
            "counters": dict(self.counters),
            "pending_uploads": self.pending_uploads,
            "ntp_synced": self.ntp_synced,
            "ffmpeg_restarts": self.buffer.restarts,
            "uptime_sec": int(now - self.started),
            "last_saved_slot": self.store.get("last_saved_slot"),
            "clock_lag_sec": self.store.get("clock_offset"),
            "fault": self.faults.fault,
            "video": dict(self.video, enabled=bool(self.cfg["video_drive_root"])),
            "alerts_version": self.alert_log.version,
            "alerts_configured": self.watcher.configured,
            "alerts_queued": len(self.watcher.queued()),
        }

    # -- threads --------------------------------------------------------
    def _beat(self, name):
        self.beats[name] = time.monotonic()

    def _wait_for_clock(self, limit=180):
        """After a power cut the Pi's clock is wrong until it reaches the internet."""
        try:
            with open("/proc/uptime", encoding="ascii") as f:
                just_booted = float(f.read().split()[0]) < 600
        except OSError:
            just_booted = False
        end = time.monotonic() + (limit if just_booted else 0)
        while not self.stop_event.is_set():
            self._beat("scheduler")
            self.check_ntp()
            if self.ntp_synced is not False or time.monotonic() >= end:
                return
            self.stop_event.wait(3)

    def run_scheduler(self):
        self._wait_for_clock()
        self.clock_ready = True
        interval = self.cfg["interval_sec"]
        slot = next_boundary(time.time(), interval) - interval
        # After a restart, finish the current slot if there is still time and it was not saved.
        if self.store.get("last_saved_slot") is None or time.time() - slot > self.cfg["retry_window_sec"]:
            slot += interval
        while not self.stop_event.is_set():
            while time.time() < slot and not self.stop_event.is_set():
                self._beat("scheduler")
                if slot - time.time() > interval:     # the clock was corrected backwards
                    slot = next_boundary(time.time(), interval)
                self.stop_event.wait(min(1.0, max(0.0, slot - time.time())))
            if self.stop_event.is_set():
                return
            try:
                self.capture_slot(slot)
            except Exception as exc:
                log(f"[capture] unexpected error {type(exc).__name__}: {exc}")
            current = next_boundary(time.time(), interval) - interval
            in_time = current > slot and time.time() - current <= self.cfg["retry_window_sec"]
            slot = current if in_time else next_boundary(max(slot, time.time()), interval)

    def run_monitor(self):
        """Watches the stream between captures, so repair starts before a picture is lost."""
        last_check, bad_since = 0.0, None
        while not self.stop_event.wait(2):
            self._beat("monitor")
            try:
                status = self.buffer.status()
                if status == "ok":
                    bad_since = None
                    self.faults.stream_ok()
                elif self.clock_ready:
                    bad_since = bad_since or time.monotonic()
                    if time.monotonic() - bad_since > 15 and not self.faults.fault:
                        self.faults.fail(time.time(), status)
                self.log_fault()
                if self.clock_ready:
                    self.repair()
                if self.clock_ready and time.monotonic() - last_check > 60:
                    last_check = time.monotonic()
                    self.check_conditions()
            except Exception as exc:
                log(f"[monitor] {type(exc).__name__}: {exc}")

    def run_notifier(self):
        last_beat = None
        while not self.stop_event.wait(5):
            try:
                if not self.watcher.configured:
                    continue
                if not self.watcher.flush():
                    self.stop_event.wait(25)
                if last_beat is None or time.monotonic() - last_beat >= 300:
                    if self.watcher.post(self.heartbeat()):
                        last_beat = time.monotonic()
                    else:
                        self.stop_event.wait(25)
            except Exception as exc:
                log(f"[notify] {type(exc).__name__}: {exc}")

    def alive(self):
        now = time.monotonic()
        return all(now - self.beats.get(n, 0) < 90 for n in ("scheduler", "monitor"))

    def run_systemd_watchdog(self):
        """Tell systemd we are alive, but only while the important threads are."""
        address = os.environ.get("NOTIFY_SOCKET")
        if not address:
            return
        address = "\0" + address[1:] if address.startswith("@") else address
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            while not self.stop_event.wait(15):
                if self.alive():
                    s.sendto(b"WATCHDOG=1", address)

    def run_uploader(self):
        last_ntp = 0.0
        while not self.stop_event.is_set():
            self.upload_event.wait(self.cfg["upload_poll_sec"])
            self.upload_event.clear()
            try:
                if time.time() - last_ntp > 600:
                    self.check_ntp()
                    last_ntp = time.time()
                self.upload_pending()
                self.prune()
                self.push_qa_csv()
            except Exception as exc:
                log(f"[upload] worker error {type(exc).__name__}: {exc}")

    def run_video(self):
        every = self.cfg["video_every_sec"]
        while not self.stop_event.is_set() and not self.clock_ready:
            self.stop_event.wait(1)
        slot = next_boundary(time.time(), every)
        while not self.stop_event.is_set():
            wait = slot - time.time()
            if wait > every:                          # the clock was corrected backwards
                slot = next_boundary(time.time(), every)
            elif wait > 0:
                self.stop_event.wait(min(1.0, wait))
            else:
                try:
                    self.record_slot(slot)
                except Exception as exc:
                    log(f"[video] unexpected error {type(exc).__name__}: {exc}")
                slot = next_boundary(max(slot, time.time()), every)

    def run_video_cleaner(self):
        while not self.stop_event.wait(5):
            video.drop_old_pieces(self.cfg["video_buffer_dir"])

    def run_video_uploader(self):
        while not self.stop_event.is_set():
            self.video_event.wait(self.cfg["upload_poll_sec"])
            self.video_event.clear()
            try:
                self.upload_videos()
            except Exception as exc:
                log(f"[video] upload error {type(exc).__name__}: {exc}")

    def start(self):
        self.buffer.start()
        self._beat("scheduler")
        self._beat("monitor")
        for name in ("scheduler", "uploader", "monitor", "notifier", "systemd_watchdog"):
            threading.Thread(target=getattr(self, "run_" + name), name=name, daemon=True).start()
        if self.cfg["video_drive_root"]:
            for name in ("video", "video_uploader", "video_cleaner"):
                threading.Thread(target=getattr(self, "run_" + name), name=name, daemon=True).start()

    def stop(self):
        self.stop_event.set()
        self.upload_event.set()
        self.video_event.set()
        self.buffer.stop()


# ── Web app ───────────────────────────────────────────────────────────────
def create_app(agent):
    from flask import Flask, Response, jsonify, send_file

    app = Flask(__name__)
    buf = agent.buffer
    med = ScaledStreamBuffer(buf, (1280, 720), 65)
    low = ScaledStreamBuffer(buf, (640, 360), 40)

    def frames_from(source):
        scaled = isinstance(source, ScaledStreamBuffer)
        if scaled:
            with source.cond:
                source.viewers += 1
        try:
            while True:
                with source.cond:
                    fresh = source.cond.wait(timeout=15)
                    frame = source.frame
                if frame and fresh:
                    yield b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + frame + b"\r\n"
                else:
                    yield b"\r\n"   # notices a viewer who has left while the camera is down
        finally:
            if scaled:
                with source.cond:
                    source.viewers -= 1

    mjpeg = "multipart/x-mixed-replace; boundary=frame"

    @app.route("/stream")
    def stream():
        return Response(frames_from(buf), mimetype=mjpeg)

    @app.route("/stream/medium")
    def stream_medium():
        return Response(frames_from(med), mimetype=mjpeg)

    @app.route("/stream/low")
    def stream_low():
        return Response(frames_from(low), mimetype=mjpeg)

    @app.route("/snapshot")
    def snapshot():
        frame, age = buf.latest()
        if frame is None or age > agent.cfg["stale_after_sec"]:
            return Response("camera feed unavailable", status=503, headers={"Cache-Control": "no-store"})
        return Response(frame, mimetype="image/jpeg",
                        headers={"Cache-Control": "no-store", "X-Frame-Age": str(round(age, 2))})

    @app.route("/videos")
    def videos():
        resp = jsonify({"videos": agent.recent_videos()})
        resp.headers["Access-Control-Allow-Origin"] = "*"
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.route("/video/<name>")
    def video_file(name):
        m = VIDEO_NAME.match(name)
        path = os.path.join(agent.video_dir, m.group(3), name) if m else None
        if not path or not os.path.isfile(path):
            return Response("no such video", status=404, headers={"Cache-Control": "no-store"})
        return send_file(os.path.abspath(path), mimetype="video/mp4", conditional=True, max_age=3600)    # phones ask for parts

    @app.route("/alerts")
    def alert_list():
        resp = jsonify({"alerts": agent.alert_log.latest()})
        resp.headers["Access-Control-Allow-Origin"] = "*"
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.route("/health")
    def health():
        resp = jsonify(agent.health())
        resp.headers["Access-Control-Allow-Origin"] = "*"
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.route("/")
    def index():
        return (f"<h2>EthoGrid capture agent {AGENT_VERSION}</h2>"
                f"<p>{agent.cfg['enclosure']} / {agent.cfg['camera_id']}</p>"
                "<p><a href='/stream'>stream</a> · <a href='/health'>health</a></p>")

    return app


def self_check(cfg):
    """Pre-flight: config parsed, tools present, one real frame arrives."""
    problems = []
    for tool in ("ffmpeg", "rclone", "curl"):
        if not shutil.which(tool):
            problems.append(f"{tool} not found")
    agent = Agent(cfg)
    agent.buffer.start()
    deadline = time.time() + 25
    while time.time() < deadline and agent.buffer.latest()[0] is None:
        time.sleep(0.5)
    frame, _ = agent.buffer.latest()
    agent.buffer.stop()
    if frame is None:
        problems.append("no frame from camera within 25 s (check IP, account, and that no other app holds the RTSP connection)")
    else:
        log(f"[check] received a {len(frame)} byte frame")
    if not agent.watcher.configured:
        log("[check] WARNING: alerts_url is not set, so no emails will be sent (see docs/ALERTS.md)")
    if not os.path.exists(cfg["camera_reboot_python"]):
        log("[check] note: automatic camera restart is not set up (see docs/ALERTS.md)")
    for p in problems:
        log(f"[check] FAIL: {p}")
    return not problems


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True)
    ap.add_argument("--check", action="store_true", help="validate config and camera, then exit")
    ap.add_argument("--test-alert", action="store_true", help="send a test email through the watcher, then exit")
    ap.add_argument("--reboot-camera", action="store_true", help="restart the camera now, to test that this works")
    args = ap.parse_args(argv)
    try:
        cfg = load_config(args.config)
    except (ConfigError, OSError, ValueError) as exc:
        log(f"[config] {exc}")
        return 2
    if args.check:
        return 0 if self_check(cfg) else 1
    agent = Agent(cfg)
    if args.reboot_camera:
        result = agent.reboot_camera()
        log(f"[reboot] {result}")
        return 0 if result == "ok" else 1
    if args.test_alert:
        agent.alert("test email", ["If you can read this, alerts from the Raspberry Pi work."])
        ok = agent.watcher.configured and agent.watcher.flush()
        log("[alert] delivered to the watcher" if ok else "[alert] FAILED: check alerts_url and alerts_secret")
        return 0 if ok else 1
    agent.start()
    log(f"[agent] {cfg['enclosure']}/{cfg['camera_id']} v{AGENT_VERSION} on port {cfg['port']}")
    create_app(agent).run(host="0.0.0.0", port=cfg["port"], threaded=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())

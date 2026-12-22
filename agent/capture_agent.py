#!/usr/bin/env python3
"""EthoGrid capture agent: one process per camera.

Pulls an RTSP stream through a single ffmpeg connection (Tapo cameras allow only
one), saves a verified greyscale PNG plus the untouched colour frame every
INTERVAL seconds on the wall clock, uploads them to Google Drive, and serves the
live MJPEG stream and a /health endpoint for the web app.

Usage: capture_agent.py --config cam1.json [--check]
"""
import argparse
import csv
import io
import json
import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import qa  # noqa: E402

AGENT_VERSION = "2.0.0"
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def log(msg):
    print(f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {msg}", flush=True)


# â”€â”€ Config â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
class ConfigError(ValueError):
    pass


DEFAULTS = {
    "rtsp_url": None,
    "ffmpeg_input_args": None,
    "interval_sec": 300,
    "rotate_180": True,
    "stale_after_sec": 10,
    "watchdog_sec": 60,
    "reconnect_delay_sec": 5,
    "jpeg_quality": 2,
    "stream_fps": 10,
    "save_color_original": True,
    "keep_local_days": 3,
    "apps_script_url": "",
    "apps_script_secret": "",
    "qa_dir": None,
    "upload_poll_sec": 30,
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
    if cfg["qa_dir"] is None:
        cfg["qa_dir"] = os.path.join(cfg["capture_dir"], "_qa")
    return cfg


# â”€â”€ RTSP -> JPEG frame buffer â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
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

    def command(self):
        c = self.cfg
        src = c["ffmpeg_input_args"] or ["-rtsp_transport", "tcp", "-i", c["rtsp_url"]]
        vf = f"fps={c['stream_fps']}" + (",hflip,vflip" if c["rotate_180"] else "")
        return ["ffmpeg", "-loglevel", "error", *src, "-vf", vf, "-f", "image2pipe",
                "-pix_fmt", "yuvj420p", "-vcodec", "mjpeg", "-q:v", str(c["jpeg_quality"]), "pipe:1"]

    def start(self):
        threading.Thread(target=self._reader, name="rtsp-reader", daemon=True).start()
        threading.Thread(target=self._watchdog, name="rtsp-watchdog", daemon=True).start()

    def stop(self):
        self._stop.set()
        proc = self._proc
        if proc and proc.poll() is None:
            proc.kill()

    def _set_frame(self, frame):
        with self.cond:
            self.frame = frame
            self._mono = time.monotonic() if frame is not None else None
            self.cond.notify_all()

    def _reader(self):
        while not self._stop.is_set():
            try:
                self._proc_started = time.monotonic()
                self._proc = subprocess.Popen(self.command(), stdout=subprocess.PIPE,
                                              stderr=subprocess.DEVNULL)
                data = b""
                while True:
                    chunk = self._proc.stdout.read(8192)
                    if not chunk:
                        break
                    data += chunk
                    while True:
                        s = data.find(b"\xff\xd8")
                        e = data.find(b"\xff\xd9", s + 2) if s != -1 else -1
                        if s == -1 or e == -1:
                            break
                        self._set_frame(data[s:e + 2])
                        data = data[e + 2:]
                self._proc.kill()
            except Exception as exc:
                log(f"[rtsp] stream error: {type(exc).__name__}")
            self._set_frame(None)
            self.restarts += 1
            self._stop.wait(self.cfg["reconnect_delay_sec"])

    def _watchdog(self):
        """Kill an ffmpeg that is alive but has produced nothing for a while."""
        while not self._stop.wait(5):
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
        threading.Thread(target=self._run, args=(source, size, quality), daemon=True).start()

    def _run(self, source, size, quality):
        while True:
            with source.cond:
                source.cond.wait()
                raw = source.frame
            if raw is None:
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


# â”€â”€ Drive / Sheet helpers â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
class Rclone:
    """Thin rclone wrapper. verify() compares hashes with `rclone check`, so a
    local file is only ever deleted once Drive holds identical bytes."""

    def __init__(self, gdrive_root, remote="gdrive", runner=subprocess.run):
        self.root = gdrive_root
        self.remote = remote
        self.run = runner

    def _common(self):
        return ["--drive-root-folder-id", self.root]

    def copy(self, local_path, remote_folder):
        try:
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


# â”€â”€ Agent â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
def next_boundary(now_epoch, interval):
    return (int(now_epoch) // int(interval) + 1) * int(interval)


class Agent:
    QA_HEADER = ["time_local", "slot_epoch", "status", "flags", "severity", "frame_age_s", "mean",
                 "std", "dhash", "raw_sha256", "png_bytes", "width", "height", "filename"]

    def __init__(self, cfg, remote=None, sheet=None):
        self.cfg = cfg
        self.buffer = RTSPBuffer(cfg)
        self.remote = remote or Rclone(cfg["gdrive_root"])
        self.sheet = sheet or SheetLogger(cfg["apps_script_url"], cfg["apps_script_secret"])
        self.lock = threading.Lock()
        self.prev = None
        self.started = time.time()
        self.counters = {"saved": 0, "skipped_stale": 0, "skipped_no_frame": 0, "errors": 0,
                         "flagged": 0, "upload_failed": 0}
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
    def _atomic_write(self, path, data):
        tmp = path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)

    def _qa_row(self, local_dt, slot, status, flags, sev, age, metrics, raw_sha, png_bytes, filename):
        path = os.path.join(self.cfg["qa_dir"], f"{self.cfg['enclosure']}-{self.cfg['camera_id']}-"
                                                f"{local_dt.strftime('%Y-%m-%d')}.csv")
        metrics = metrics or {}
        row = [local_dt.isoformat(timespec="seconds"), int(slot), status, "|".join(flags), sev,
               "" if age is None else round(age, 2), metrics.get("mean", ""), metrics.get("std", ""),
               metrics.get("dhash", ""), (raw_sha or "")[:16], png_bytes or "", metrics.get("width", ""),
               metrics.get("height", ""), filename]
        with self.lock:
            new = not os.path.exists(path)
            with open(path, "a", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                if new:
                    w.writerow(self.QA_HEADER)
                w.writerow(row)

    def _skip(self, local_dt, slot, status, age, base):
        self.counters[status] += 1
        sev = "fail"
        self.last_capture = {"slot_epoch": int(slot), "time_local": local_dt.isoformat(timespec="seconds"),
                             "status": status, "flags": [], "severity": sev, "filename": None}
        self._qa_row(local_dt, slot, status, [], sev, age, None, None, None, base + ".png")
        log(f"[capture] {base}: {status} (frame age {None if age is None else round(age, 1)}s), nothing saved")
        return None

    def capture_once(self, slot_epoch=None):
        slot = time.time() if slot_epoch is None else slot_epoch
        local_dt = datetime.fromtimestamp(slot).astimezone()
        date_str = local_dt.strftime("%Y-%m-%d")
        base = self.base_name(local_dt)
        frame, age = self.buffer.latest()
        if frame is None:
            return self._skip(local_dt, slot, "skipped_no_frame", age, base)
        if age > self.cfg["stale_after_sec"]:
            return self._skip(local_dt, slot, "skipped_stale", age, base)
        try:
            from PIL import Image
            color = Image.open(io.BytesIO(frame))
            color.load()
            gray = color.convert("L")
            metrics = qa.compute_metrics(gray)
            raw_sha = qa.sha256_bytes(frame)
            flags = qa.evaluate(metrics, raw_sha, len(frame), self.prev)
            sev = qa.severity(flags)

            day_dir = os.path.join(self.cfg["capture_dir"], date_str)
            os.makedirs(day_dir, exist_ok=True)
            orig_name = None
            if self.cfg["save_color_original"]:
                os.makedirs(os.path.join(day_dir, "originals"), exist_ok=True)
                orig_name = base + ".jpg"
                self._atomic_write(os.path.join(day_dir, "originals", orig_name), frame)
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
            self._atomic_write(os.path.join(day_dir, base + ".json"),
                               json.dumps(sidecar, indent=2).encode("utf-8"))
            self._atomic_write(os.path.join(day_dir, base + ".png"), png_bytes)  # last: triggers upload

            self.prev = {"raw_sha": raw_sha, "dhash": metrics["dhash"]}
            self.counters["saved"] += 1
            if flags:
                self.counters["flagged"] += 1
            self.last_capture = {"slot_epoch": int(slot), "time_local": local_dt.isoformat(timespec="seconds"),
                                 "status": "saved", "flags": flags, "severity": sev, "filename": base + ".png"}
            self._qa_row(local_dt, slot, "saved", flags, sev, age, metrics, raw_sha, len(png_bytes), base + ".png")
            log(f"[capture] {base}.png saved ({metrics['width']}x{metrics['height']}) flags={flags or 'none'}")
            self.pending_uploads += 1
            self.upload_event.set()
            return sidecar
        except Exception as exc:
            self.counters["errors"] += 1
            self.last_capture = {"slot_epoch": int(slot), "time_local": local_dt.isoformat(timespec="seconds"),
                                 "status": "error", "flags": [], "severity": "fail", "filename": None}
            self._qa_row(local_dt, slot, "error", [type(exc).__name__], "fail", age, None, None, None, base + ".png")
            log(f"[capture] {base}: error {type(exc).__name__}: {exc}")
            return None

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
        }

    # -- threads --------------------------------------------------------
    def run_scheduler(self):
        while not self.stop_event.is_set():
            slot = next_boundary(time.time(), self.cfg["interval_sec"])
            while time.time() < slot and not self.stop_event.is_set():
                time.sleep(min(1.0, max(0.0, slot - time.time())))
            if self.stop_event.is_set():
                return
            try:
                self.capture_once(slot)
            except Exception as exc:
                log(f"[capture] unexpected error {type(exc).__name__}: {exc}")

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

    def start(self):
        self.buffer.start()
        threading.Thread(target=self.run_scheduler, name="scheduler", daemon=True).start()
        threading.Thread(target=self.run_uploader, name="uploader", daemon=True).start()

    def stop(self):
        self.stop_event.set()
        self.upload_event.set()
        self.buffer.stop()


# â”€â”€ Web app â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
def create_app(agent):
    from flask import Flask, Response, jsonify

    app = Flask(__name__)
    buf = agent.buffer
    med = ScaledStreamBuffer(buf, (1280, 720), 65)
    low = ScaledStreamBuffer(buf, (640, 360), 40)

    def frames_from(source):
        while True:
            with source.cond:
                source.cond.wait(timeout=15)
                frame = source.frame
            if frame:
                yield b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + frame + b"\r\n"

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
                "<p><a href='/stream'>stream</a> Â· <a href='/health'>health</a></p>")

    return app


def self_check(cfg):
    """Pre-flight: config parsed, tools present, one real frame arrives."""
    import shutil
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
    for p in problems:
        log(f"[check] FAIL: {p}")
    return not problems


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True)
    ap.add_argument("--check", action="store_true", help="validate config and camera, then exit")
    args = ap.parse_args(argv)
    try:
        cfg = load_config(args.config)
    except (ConfigError, OSError, ValueError) as exc:
        log(f"[config] {exc}")
        return 2
    if args.check:
        return 0 if self_check(cfg) else 1
    agent = Agent(cfg)
    agent.start()
    log(f"[agent] {cfg['enclosure']}/{cfg['camera_id']} v{AGENT_VERSION} on port {cfg['port']}")
    create_app(agent).run(host="0.0.0.0", port=cfg["port"], threaded=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())

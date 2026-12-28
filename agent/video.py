"""Saves short clips of the camera's own video, without re-encoding it.

A Tapo camera allows one connection, so the ffmpeg process that feeds the
pictures also writes the untouched video into short pieces (kept in memory on
the Pi). A clip is those pieces joined together: full quality, almost no CPU.

A clip in which the picture stood still or packets are missing is refused and
recorded again: like the pictures, a video is either real or missing.
"""
import glob
import hashlib
import os
import re
import subprocess
import time

PIECE_SEC = 2
NAME = "p-%Y%m%d-%H%M%S.ts"
KEEP_SEC = 100          # how long pieces are kept


class ClipError(Exception):
    pass


def ffmpeg_major():
    out = subprocess.run(["ffmpeg", "-version"], capture_output=True, text=True, timeout=20).stdout
    m = re.search(r"version \D?(\d+)", out)
    return int(m.group(1)) if m else 5


def piece_args(folder):
    """Extra ffmpeg output: the camera's video, copied, one file per PIECE_SEC, named by start time."""
    return ["-map", "0:v:0", "-c:v", "copy", "-an", "-bsf:v", "dump_extra", "-f", "segment", "-segment_format", "mpegts",
            "-segment_time", str(PIECE_SEC), "-strftime", "1", os.path.join(folder, NAME).replace("\\", "/")]


def pieces(folder):
    found = []
    for p in glob.glob(os.path.join(folder, "p-*.ts")):
        try:
            found.append((time.mktime(time.strptime(os.path.basename(p), NAME)), p))
        except ValueError:
            pass
    return sorted(found)


def drop_old_pieces(folder, now=None):
    for start, p in pieces(folder):
        if start < (now or time.time()) - KEEP_SEC:
            try:
                os.remove(p)
            except OSError:
                pass


def packet_times(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "packet=pts_time",
                        "-of", "csv=p=0", path], capture_output=True, text=True, timeout=60)
    times = []
    for line in r.stdout.splitlines():
        try:
            times.append(float(line.strip().rstrip(",")))
        except ValueError:
            pass
    return sorted(times)


def _wait(seconds, stop):
    if stop is not None:
        if stop.wait(seconds):
            raise ClipError("stopping")
    else:
        time.sleep(seconds)


def watch(buffer, until, max_still_sec, stop=None):
    """Follow the live frames until `until`, so a frozen picture is noticed even if data keeps coming."""
    last_hash, last_new = None, time.monotonic()
    while time.time() < until:
        frame, _ = buffer.latest()
        if frame is None:
            raise ClipError("the camera feed dropped")
        digest = hashlib.sha1(frame).digest()
        if digest != last_hash:
            last_hash, last_new = digest, time.monotonic()
        elif time.monotonic() - last_new > max_still_sec:
            raise ClipError("the picture was frozen")
        _wait(0.25, stop)


def join(files, out, seconds, rotate):
    turn_in, turn_out = [], []
    if rotate:      # stored as an instruction to the player; the video itself is untouched
        if ffmpeg_major() >= 6:
            turn_in = ["-display_rotation", "180"]
        else:
            turn_out = ["-metadata:s:v:0", "rotate=180"]
    r = subprocess.run(["ffmpeg", "-y", "-loglevel", "error", *turn_in, "-i",
                        "concat:" + "|".join(f.replace("\\", "/") for f in files), "-map", "0:v:0", "-c", "copy",
                        *turn_out, "-t", str(seconds), "-movflags", "+faststart", "-f", "mp4", out],
                       capture_output=True, timeout=90)
    if r.returncode != 0:
        raise ClipError("the pieces could not be joined")


def record_clip(buffer, folder, path, seconds, rotate=True, max_still_sec=4, stop=None):
    """Save the next `seconds` of video to `path`, or raise ClipError and leave nothing behind."""
    part = path + ".part"
    os.makedirs(os.path.dirname(path), exist_ok=True)
    start = time.time()
    try:
        watch(buffer, start + seconds, max_still_sec, stop)
        for _ in range(60):             # the last piece is complete once a later one has begun
            found = pieces(folder)
            if found and found[-1][0] > start + seconds:
                break
            _wait(0.25, stop)
        else:
            raise ClipError("the camera's video stopped arriving")
        before = [f for t, f in found if t <= start]
        files = before[-1:] + [f for t, f in found if start < t <= start + seconds]
        join(files, part, seconds, rotate)
        times = packet_times(part)
        if not times or times[-1] - times[0] < seconds * 0.9:
            raise ClipError("part of the video is missing")
        if max((b - a for a, b in zip(times, times[1:])), default=0) > max_still_sec:
            raise ClipError("the video has a gap")
        os.replace(part, path)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ClipError(type(exc).__name__) from exc
    finally:
        if os.path.exists(part):
            os.remove(part)

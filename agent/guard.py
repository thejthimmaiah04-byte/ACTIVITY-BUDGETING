"""Decides whether a camera frame is a new, live picture.

Rejections are only for pictures that cannot be new. A resting animal is never
a reason to reject: two genuine pictures of a motionless enclosure still differ
by camera noise. Measured on D-4 (Nov-Dec 2026), genuine consecutive pictures
differ by 3.6 grey levels or more on average; a repeated picture by 0 to 0.24.
"""
import io
import os
from datetime import datetime

from PIL import Image, ImageChops, ImageDraw, ImageStat

import clock_reader
import qa
from state import atomic_write

RECENT_HASHES = 600       # about two days at 5-minute intervals
SAME_CLOCK_SEC = 2        # a clock that moved less than this has stopped
MIN_ELAPSED_SEC = 30      # do not judge the clock on pictures taken seconds apart


def scene_change(a, b, rotated):
    """Mean absolute grey-level difference, ignoring the burned-in clock."""
    if a.size != b.size:
        return None
    diff = ImageChops.difference(a, b)
    ImageDraw.Draw(diff).rectangle(clock_reader.clock_box(diff.size, rotated), fill=0)
    return round(ImageStat.Stat(diff).mean[0], 3)


class Verdict:
    def __init__(self):
        self.reject = None       # reason, or None when the picture is new
        self.clock = None        # datetime read from the picture
        self.lag = None          # seconds the picture is behind the Pi's clock
        self.change = None       # difference from the last saved picture


class FrameGuard:
    def __init__(self, store, state_dir, rotated, min_change):
        self.store = store
        self.last_path = os.path.join(state_dir, "last_saved.jpg")
        self.rotated = rotated
        self.min_change = min_change
        self.last_gray = None
        try:
            with open(self.last_path, "rb") as f:
                self.last_gray = Image.open(io.BytesIO(f.read())).convert("L")
        except (OSError, ValueError):
            pass

    def check(self, gray, raw_sha, metrics, now):
        v = Verdict()
        v.clock = clock_reader.read_clock(gray, self.rotated)
        if v.clock:
            v.lag = round(now - v.clock.timestamp(), 1)
        if raw_sha in self.store.get("recent_sha", []):
            v.reject = "duplicate_frame"
            return v
        last_clock, last_time = self.store.get("last_clock"), self.store.get("last_saved_at", 0)
        if (v.clock and last_clock and now - last_time > MIN_ELAPSED_SEC
                and abs(v.clock.timestamp() - last_clock) <= SAME_CLOCK_SEC):
            v.reject = "clock_stopped"
            return v
        if self.last_gray is not None:
            v.change = scene_change(gray, self.last_gray, self.rotated)
            # A black or blank picture has no noise to measure, so it is not judged here.
            blank = metrics["std"] < qa.FLAT_STD or metrics["mean"] < qa.DARK_MEAN or metrics["mean"] > qa.BRIGHT_MEAN
            if v.change is not None and v.change < self.min_change and not blank:
                v.reject = "frozen_picture"
        return v

    def accept(self, frame, gray, raw_sha, verdict, slot, now):
        recent = (self.store.get("recent_sha", []) + [raw_sha])[-RECENT_HASHES:]
        self.store.update(recent_sha=recent, last_saved_slot=int(slot), last_saved_at=now,
                          last_clock=verdict.clock.timestamp() if verdict.clock else None)
        self.last_gray = gray
        atomic_write(self.last_path, frame)


def clock_text(clock):
    return clock.isoformat() if isinstance(clock, datetime) else None

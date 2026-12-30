"""The list behind the bell in the app: every problem, when it began and when it ended."""
import json
import os
import threading
import time

from state import atomic_write

KEEP = 200


class AlertLog:
    def __init__(self, path, clock=time.time):
        self.path, self.clock, self.lock = path, clock, threading.RLock()
        self.items = []
        self.version = str(time.time_ns())      # changes with the list, so the app knows when to fetch it
        try:
            with open(path, encoding="utf-8") as f:
                loaded = json.load(f)
            self.items = [a for a in loaded if isinstance(a, dict) and {"id", "kind", "start"} <= set(a)]
        except (OSError, ValueError, TypeError):
            pass                    # a lost history must never stop the capture

    def _save(self):
        self.version = str(time.time_ns())
        try:
            atomic_write(self.path, json.dumps(self.items).encode("utf-8"))
        except OSError as exc:      # full SD card: carry on from memory
            print(f"[alert] history not written: {type(exc).__name__}", flush=True)

    def _open(self, kind):
        return next((a for a in self.items if a["kind"] == kind and not a.get("end")), None)

    def begin(self, kind, title, text, level="problem"):
        """Record a problem. While it lasts, only its text changes."""
        with self.lock:
            item = self._open(kind)
            if item is None:
                now = int(self.clock())
                ids = {a["id"] for a in self.items}
                n = now
                while f"{n}-{kind}" in ids:
                    n += 1
                self.items = [{"id": f"{n}-{kind}", "kind": kind, "level": level, "title": title, "text": text,
                               "start": now, "end": None}, *self.items][:KEEP]
            elif item["text"] == text and item["title"] == title:
                return
            else:
                item.update(title=title, text=text)
            self._save()

    def end(self, *kinds):
        with self.lock:
            ended = [a for a in self.items if a["kind"] in kinds and not a.get("end")]
            for a in ended:
                a["end"] = int(self.clock())
            if ended:
                self._save()

    def latest(self):
        with self.lock:
            return [dict(a) for a in self.items]

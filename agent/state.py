"""Small JSON state file that survives restarts and power cuts."""
import json
import os
import threading


def atomic_write(path, data):
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


class StateStore:
    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()
        self.data = {}
        os.makedirs(os.path.dirname(path), exist_ok=True)
        try:
            with open(path, encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                self.data = loaded
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            try:
                os.replace(path, path + ".bad")  # keep the evidence, start clean
            except OSError:
                pass

    def get(self, key, default=None):
        with self.lock:
            return self.data.get(key, default)

    def update(self, **values):
        with self.lock:
            self.data.update(values)
            try:
                atomic_write(self.path, json.dumps(self.data).encode("utf-8"))
            except OSError as exc:   # full SD card: carry on from memory
                print(f"[state] not written: {type(exc).__name__}", flush=True)

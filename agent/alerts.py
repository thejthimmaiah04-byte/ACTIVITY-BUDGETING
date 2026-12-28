"""Sends alerts and heartbeats to the watcher (a Google Apps Script web app).

The watcher sends the emails, so the addresses are kept there and not on the Pi.
Alerts are written to disk first and retried until the watcher confirms them.
"""
import json
import os
import subprocess
import time
import uuid

from state import atomic_write

MAX_QUEUED = 500


class Watcher:
    def __init__(self, url, secret, outbox, runner=subprocess.run):
        self.url, self.secret, self.outbox, self.run = url, secret, outbox, runner
        self.last_ok = None
        self._last_ns = 0
        os.makedirs(outbox, exist_ok=True)

    @property
    def configured(self):
        return bool(self.url)

    def post(self, payload):
        """True only when the watcher itself answered {"ok": true}."""
        if not self.url:
            return False
        try:
            r = self.run(["curl", "-s", "-L", "--max-time", "40", "-H", "Content-Type: application/json",
                          "-d", "@-", self.url],
                         input=json.dumps({**payload, "secret": self.secret}),
                         capture_output=True, text=True, timeout=50)
            ok = r.returncode == 0 and json.loads(r.stdout).get("ok") is True
        except Exception:
            ok = False
        if ok:
            self.last_ok = time.time()
        return ok

    def queue(self, payload):
        names = self.queued()
        for old in names[:max(0, len(names) - MAX_QUEUED + 1)]:
            os.remove(os.path.join(self.outbox, old))
        self._last_ns = max(time.time_ns(), self._last_ns + 1)    # same clock tick: still in order
        alert_id = f"{self._last_ns:020d}-{uuid.uuid4().hex[:8]}"
        payload = {**payload, "type": "alert", "id": alert_id}
        try:
            atomic_write(os.path.join(self.outbox, alert_id + ".json"), json.dumps(payload).encode("utf-8"))
        except OSError:              # full SD card: the alert matters most now, so send it directly
            self.post(payload)

    def queued(self):
        return sorted(n for n in os.listdir(self.outbox) if n.endswith(".json"))

    def flush(self):
        """Send queued alerts, oldest first. Stops at the first failure."""
        for name in self.queued():
            path = os.path.join(self.outbox, name)
            try:
                with open(path, encoding="utf-8") as f:
                    payload = json.load(f)
            except (OSError, ValueError):
                os.replace(path, path + ".bad")
                continue
            if not self.post(payload):
                return False
            os.remove(path)
        return True

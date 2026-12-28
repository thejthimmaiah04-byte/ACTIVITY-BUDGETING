#!/usr/bin/env python3
"""
Keeps one Cloudflare quick tunnel per camera alive, and its address in config.json
on GitHub, which is where the app looks for it.

Cloudflare can delete a quick tunnel at any time. cloudflared then retries the dead
one for ever without exiting, so this checks each tunnel and replaces a dead one.
Runs as tunnel.service from /home/lenovo/tunnel.py. Install with deploy/install_tunnel.sh
"""
import base64
import json
import re
import subprocess
import sys
import threading
import time
import urllib.request

REPO = "thejthimmaiah04-byte/ACTIVITY-BUDGETING"
CONFIG_API = f"https://api.github.com/repos/{REPO}/contents/config.json"
TOKEN_FILE = "/home/lenovo/.gh_token"
TUNNELS = [
    {"port": 8081, "enclosure_id": "enc2", "camera_id": "cam1"},
    {"port": 8082, "enclosure_id": "enc2", "camera_id": "cam2"},
]
CHECK_SEC = 20
DEAD_SEC = 180          # no connection for this long, with working internet
DELETED_COUNT = 3       # "Tunnel not found" answers in a row; it never comes back after that
START_SEC = 90          # time allowed for a new tunnel to get its address
PUBLISH_SEC = 600       # how often to confirm that the app still has the right address
RETRY_SEC = (30, 60, 120, 300, 600)     # Cloudflare limits how fast new tunnels may be made

URL = re.compile(r"https://(?!api\.)[a-z0-9-]+\.trycloudflare\.com")
_github_lock = threading.Lock()


def log(msg):
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} [tunnel] {msg}", flush=True)


def http(url, data=None, headers=None, method=None, timeout=20):
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def internet_ok():
    try:
        http("https://www.cloudflare.com/cdn-cgi/trace", headers={"User-Agent": "ethogrid-tunnel"}, timeout=10)
        return True
    except Exception:
        return False


def connected(metrics_port):
    """cloudflared's own view: does it have a live connection to Cloudflare?"""
    try:
        return json.loads(http(f"http://127.0.0.1:{metrics_port}/ready", timeout=5)).get("readyConnections", 0) > 0
    except Exception:       # it answers 503 when it has none
        return False


def publish(url, enclosure_id, camera_id):
    """Make config.json hold this address. Writes only if it differs. Raises on failure."""
    with _github_lock:
        with open(TOKEN_FILE) as f:
            headers = {"Authorization": f"token {f.read().strip()}", "User-Agent": "ethogrid-tunnel",
                       "Accept": "application/vnd.github.v3+json", "Content-Type": "application/json"}
        data = json.loads(http(CONFIG_API, headers=headers))
        config = json.loads(base64.b64decode(data["content"]))
        cams = [c for e in config.get("enclosures", []) if e.get("id") == enclosure_id
                for c in e.get("cameras", []) if c.get("id") == camera_id]
        if not cams or all(c.get("url") == url for c in cams):
            return False
        for c in cams:
            c["url"] = url
        body = {"message": "chore: update tunnel URL", "sha": data["sha"],
                "content": base64.b64encode((json.dumps(config, indent=2) + "\n").encode()).decode()}
        http(CONFIG_API, data=json.dumps(body).encode(), headers=headers, method="PUT")
        return True


class Tunnel:
    def __init__(self, port, enclosure_id, camera_id, popen=subprocess.Popen, connected=connected,
                 internet_ok=internet_ok, publish=publish, clock=time.monotonic, sleep=time.sleep):
        self.port, self.metrics_port = port, port + 10000
        self.ids, self.name = (enclosure_id, camera_id), f"{enclosure_id}/{camera_id}"
        self.popen, self.connected, self.internet_ok = popen, connected, internet_ok
        self.publish, self.clock, self.sleep = publish, clock, sleep
        self.url, self.deleted = None, 0

    def read(self, proc):
        """Follow cloudflared's output: its address, and whether Cloudflare has dropped the tunnel."""
        for line in proc.stdout:
            sys.stdout.write(line)
            sys.stdout.flush()
            found = URL.search(line)
            if found and not self.url:
                self.url = found.group(0)
            if "Tunnel not found" in line:
                self.deleted += 1
            elif "Registered tunnel connection" in line:
                self.deleted = 0

    def why_dead(self, now, started, last_good):
        if self.deleted >= DELETED_COUNT:
            return "Cloudflare deleted it"
        if not self.url:
            return "it got no address" if now - started > START_SEC else None
        if now - last_good > DEAD_SEC and self.internet_ok():
            return f"no connection for {int(now - last_good)} s"
        return None         # an internet outage is waited out: the same address then works again

    def run_once(self):
        """Run one tunnel until it dies. Returns how long it was connected."""
        self.url, self.deleted = None, 0
        proc = self.popen(["cloudflared", "tunnel", "--no-autoupdate", "--metrics", f"127.0.0.1:{self.metrics_port}",
                           "--url", f"http://localhost:{self.port}"],
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
        threading.Thread(target=self.read, args=(proc,), daemon=True).start()
        started = last_good = self.clock()
        next_publish, good_for, reason = 0, 0, None
        try:
            while not reason:
                self.sleep(2 if not self.url else CHECK_SEC)
                now = self.clock()
                if proc.poll() is not None:
                    reason = f"cloudflared exited ({proc.returncode})"
                    break
                if self.url and self.connected(self.metrics_port):
                    last_good, good_for = now, now - started
                    if now >= next_publish:
                        try:
                            if self.publish(self.url, *self.ids):
                                log(f"GitHub updated {self.name} -> {self.url}")
                            next_publish = now + PUBLISH_SEC
                        except Exception as e:
                            log(f"could not update GitHub for {self.name}, will retry: {type(e).__name__} {e}")
                            next_publish = now + 60
                reason = self.why_dead(now, started, last_good)
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
        log(f"{self.name}: replacing the tunnel, {reason}")
        return good_for

    def run(self):
        failures = 0
        while True:
            try:
                good_for = self.run_once()
            except Exception as e:
                log(f"{self.name}: {type(e).__name__} {e}")
                good_for = 0
            failures = 0 if good_for > 600 else failures + 1
            self.sleep(RETRY_SEC[min(failures, len(RETRY_SEC) - 1)])


def main():
    threads = [threading.Thread(target=Tunnel(**t).run) for t in TUNNELS]
    for th in threads:
        th.start()
        time.sleep(5)
    for th in threads:
        th.join()


if __name__ == "__main__":
    main()

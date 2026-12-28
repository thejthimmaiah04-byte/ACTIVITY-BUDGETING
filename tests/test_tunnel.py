import base64
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "agent"))
import tunnel  # noqa: E402

ADDRESS = "INF |  https://new-name-here.trycloudflare.com  |\n"
GONE = 'ERR Register tunnel error from server side error="Unauthorized: Tunnel not found"\n'


class Proc:
    def __init__(self, lines, dies_at=None):
        self.stdout, self.returncode, self.stopped = iter(lines), None, False

    def poll(self):
        return self.returncode

    def terminate(self):
        self.stopped, self.returncode = True, -15

    def wait(self, timeout=None):
        return self.returncode


def make(lines, connected, internet=lambda: True, publish=lambda *a: True, limit=5000):
    now = [0.0]

    def sleep(s):
        import time
        time.sleep(0.002)           # let the reader thread run
        now[0] += s
        assert now[0] < limit, "still waiting"
    proc = Proc(lines)
    t = tunnel.Tunnel(8081, "enc2", "cam1", popen=lambda *a, **k: proc, connected=lambda p: connected(now[0]),
                      internet_ok=internet, publish=publish, clock=lambda: now[0], sleep=sleep)
    return t, proc, now


def test_a_tunnel_deleted_by_cloudflare_is_replaced():
    t, proc, now = make([ADDRESS, GONE, GONE, GONE], lambda n: False)
    t.run_once()
    assert proc.stopped and now[0] < 60


def test_a_tunnel_without_connection_is_replaced_when_the_internet_works():
    t, proc, now = make([ADDRESS], lambda n: n < 1000)
    assert t.run_once() > 900
    assert proc.stopped and 1000 < now[0] < 1000 + tunnel.DEAD_SEC + 60


def test_an_internet_outage_is_waited_out_with_the_same_address():
    t, proc, _ = make([ADDRESS], lambda n: n < 500, internet=lambda: False)
    with pytest.raises(AssertionError, match="still waiting"):
        t.run_once()


def test_a_tunnel_that_never_gets_an_address_is_replaced():
    t, proc, now = make(["ERR failed to request quick Tunnel https://api.trycloudflare.com\n"], lambda n: False)
    t.run_once()
    assert t.url is None and proc.stopped and now[0] < tunnel.START_SEC + 10


def test_a_failed_github_update_is_retried_and_rechecked():
    calls = []

    def publish(url, *ids):
        calls.append((url, ids))
        if len(calls) < 3:
            raise OSError("no network")
        return True
    t, _, _ = make([ADDRESS], lambda n: n < 2000, publish=publish)
    t.run_once()
    assert len(calls) >= 5 and set(calls) == {("https://new-name-here.trycloudflare.com", ("enc2", "cam1"))}


def test_publish_changes_only_this_camera_and_only_when_needed(tmp_path, monkeypatch):
    (tmp_path / "t").write_text("x")
    monkeypatch.setattr(tunnel, "TOKEN_FILE", str(tmp_path / "t"))
    store = {"enclosures": [{"id": "enc2", "cameras": [{"id": "cam1", "url": "old1"}, {"id": "cam2", "url": "old2"}]}]}
    puts = []

    def http(url, data=None, headers=None, method=None, timeout=20):
        if method == "PUT":
            puts.append(json.loads(data))
            store.update(json.loads(base64.b64decode(puts[-1]["content"])))
        return json.dumps({"sha": "s", "content": base64.b64encode(json.dumps(store).encode()).decode()})
    monkeypatch.setattr(tunnel, "http", http)
    assert tunnel.publish("new1", "enc2", "cam1") is True
    assert tunnel.publish("new1", "enc2", "cam1") is False
    assert tunnel.publish("x", "enc9", "cam1") is False
    assert len(puts) == 1 and [c["url"] for c in store["enclosures"][0]["cameras"]] == ["new1", "old2"]

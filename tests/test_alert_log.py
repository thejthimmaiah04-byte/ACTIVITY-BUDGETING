import json

import capture_agent
import video
from alert_log import KEEP, AlertLog

LIVE = ["-re", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=10"]


def test_a_problem_is_one_entry_with_a_start_and_an_end(tmp_path):
    now = [1000]
    path = str(tmp_path / "a.json")
    log = AlertLog(path, clock=lambda: now[0])
    log.begin("frozen", "Picture frozen", "one")
    now[0] = 1060
    log.begin("frozen", "Picture frozen", "two")
    log = AlertLog(path, clock=lambda: now[0])          # a restart in the middle of it
    log.begin("frozen", "Picture frozen", "two")
    log.end("frozen", "offline")
    log.end("frozen")
    assert [(a["start"], a["end"], a["text"]) for a in log.latest()] == [(1000, 1060, "two")]
    log.begin("frozen", "Picture frozen", "again")
    assert len(log.latest()) == 2 and log.latest()[0]["end"] is None
    assert len({a["id"] for a in log.latest()}) == 2


def test_history_is_limited_and_a_damaged_file_is_ignored(tmp_path):
    p = tmp_path / "a.json"
    p.write_text("{broken")
    log = AlertLog(str(p), clock=lambda: 5)
    for _ in range(KEEP + 5):
        log.begin("x", "t", "t")
        log.end("x")
    assert len(json.loads(p.read_text())) == KEEP


def test_faults_reach_the_app_and_clear(make_agent):
    agent, _, _ = make_agent(LIVE)
    client = capture_agent.create_app(agent).test_client()
    agent.faults.fail(1000, "stale")
    agent.log_fault()
    agent.faults.fail(1000, "offline")
    agent.log_fault()
    r = client.get("/alerts")
    items = r.get_json()["alerts"]
    assert r.headers["Access-Control-Allow-Origin"] == "*"
    assert [(a["kind"], bool(a["end"])) for a in items] == [("offline", False), ("frozen", True)]
    agent.faults.recovered()
    agent.log_fault()
    assert all(a["end"] for a in client.get("/alerts").get_json()["alerts"])


def test_a_frozen_clip_is_reported_at_once_and_clears_with_the_next(make_agent, monkeypatch):
    agent, _, _ = make_agent(LIVE, video_drive_root="V", min_free_mb=0)
    seen = []

    def frozen(*a, **k):
        raise video.ClipError("the picture was frozen")

    def good(buffer, folder, path, *a, **k):
        seen.extend(agent.alert_log.latest())
        import os
        os.makedirs(os.path.dirname(path), exist_ok=True)
        open(path, "wb").close()
    monkeypatch.setattr(agent.stop_event, "wait", lambda s: monkeypatch.setattr(video, "record_clip", good))
    monkeypatch.setattr(video, "record_clip", frozen)
    import time
    assert agent.record_slot(time.time())
    assert [(a["title"], a["end"]) for a in seen] == [("Video frozen", None)]
    assert agent.alert_log.latest()[0]["end"]

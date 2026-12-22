import csv
import glob
import io
import json
import os
import time

import pytest
from PIL import Image

import capture_agent
from conftest import needs_ffmpeg, wait_for

LIVE = ["-re", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=10"]


def still_source(path):
    return ["-re", "-loop", "1", "-i", str(path), "-t", "60"]


def has_frame(agent):
    return agent.buffer.latest()[0] is not None


def png_files(agent):
    return glob.glob(os.path.join(agent.cfg["capture_dir"], "*", "*.png"))


def qa_rows(agent):
    rows = []
    for p in glob.glob(os.path.join(agent.cfg["qa_dir"], "*.csv")):
        with open(p, newline="", encoding="utf-8") as f:
            rows += list(csv.DictReader(f))
    return rows


# ── config ────────────────────────────────────────────────────────────────
BASE = {"enclosure": "D-4", "camera_id": "cam1", "port": 8081, "capture_dir": "/tmp/x",
        "gdrive_root": "R", "rtsp_url": "rtsp://u:p@10.0.0.5:554/stream1"}


def test_valid_config_loads_and_sets_defaults():
    cfg = capture_agent.load_config(BASE)
    assert cfg["interval_sec"] == 300 and cfg["rotate_180"] is True
    assert cfg["qa_dir"].endswith("_qa")


@pytest.mark.parametrize("patch", [
    {"camera_id": "cam 1"}, {"enclosure": "D 4"}, {"port": "8081"}, {"port": 70000},
    {"rtsp_url": "http://x"}, {"rtsp_url": "rtsp://USER:PASS@CAMERA_IP:554/stream1"},
    {"interval_sec": 5}, {"stale_after_sec": 0}, {"keep_local_days": -1},
])
def test_invalid_config_is_rejected(patch):
    with pytest.raises(capture_agent.ConfigError):
        capture_agent.load_config({**BASE, **patch})


def test_missing_required_key_is_rejected():
    bad = dict(BASE)
    del bad["gdrive_root"]
    with pytest.raises(capture_agent.ConfigError):
        capture_agent.load_config(bad)


def test_next_boundary_aligns_to_the_interval():
    assert capture_agent.next_boundary(1000, 300) == 1200
    assert capture_agent.next_boundary(1200, 300) == 1500
    assert capture_agent.next_boundary(1199.9, 300) == 1200


# ── capture ───────────────────────────────────────────────────────────────
@needs_ffmpeg
def test_fresh_frame_is_saved_with_sidecar_and_original(make_agent):
    agent, _, _ = make_agent(LIVE)
    assert wait_for(lambda: has_frame(agent))
    sidecar = agent.capture_once(1_700_000_000)
    assert sidecar and sidecar["severity"] in ("ok", "warn")
    pngs = png_files(agent)
    assert len(pngs) == 1
    day = os.path.dirname(pngs[0])
    base = os.path.basename(pngs[0])[:-4]
    assert os.path.exists(os.path.join(day, base + ".json"))
    assert os.path.exists(os.path.join(day, "originals", base + ".jpg"))
    img = Image.open(pngs[0])
    assert img.mode == "L" and img.size == (640, 360)
    assert sidecar["png_sha256"]
    assert sidecar["rotation_deg"] == 180
    assert base.startswith("T-1-cam1-")


@needs_ffmpeg
def test_png_hash_in_sidecar_matches_file(make_agent):
    import qa
    agent, _, _ = make_agent(LIVE)
    assert wait_for(lambda: has_frame(agent))
    sidecar = agent.capture_once(1_700_000_000)
    assert qa.sha256_file(png_files(agent)[0]) == sidecar["png_sha256"]


@needs_ffmpeg
def test_rotation_is_applied_to_saved_images(tmp_path, make_agent):
    marker = Image.new("RGB", (320, 240), (0, 0, 0))
    marker.paste(Image.new("RGB", (80, 60), (255, 255, 255)), (0, 0))  # white block top-left
    still = tmp_path / "marker.jpg"
    marker.save(still, quality=95)

    agent, _, _ = make_agent(still_source(still), rotate_180=True)
    assert wait_for(lambda: has_frame(agent))
    agent.capture_once(1_700_000_000)
    img = Image.open(png_files(agent)[0])
    assert img.getpixel((10, 10)) < 60                       # top-left now dark
    assert img.getpixel((img.width - 10, img.height - 10)) > 200  # block moved bottom-right


@needs_ffmpeg
def test_no_rotation_when_disabled(tmp_path, make_agent):
    marker = Image.new("RGB", (320, 240), (0, 0, 0))
    marker.paste(Image.new("RGB", (80, 60), (255, 255, 255)), (0, 0))
    still = tmp_path / "marker.jpg"
    marker.save(still, quality=95)
    agent, _, _ = make_agent(still_source(still), rotate_180=False)
    assert wait_for(lambda: has_frame(agent))
    sidecar = agent.capture_once(1_700_000_000)
    img = Image.open(png_files(agent)[0])
    assert img.getpixel((10, 10)) > 200 and sidecar["rotation_deg"] == 0


@needs_ffmpeg
def test_stale_frame_is_never_saved(make_agent):
    agent, _, _ = make_agent(LIVE, stale_after_sec=2)
    assert wait_for(lambda: has_frame(agent))
    agent.buffer._mono -= 30  # pretend the feed went quiet 30 s ago
    assert agent.buffer.status() == "stale"
    assert agent.capture_once(1_700_000_000) is None
    assert png_files(agent) == []
    assert agent.counters["skipped_stale"] == 1
    row = qa_rows(agent)[0]
    assert row["status"] == "skipped_stale" and row["severity"] == "fail"


@needs_ffmpeg
def test_dead_stream_clears_frame_and_is_never_saved(make_agent):
    src = ["-re", "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=10:duration=1"]
    agent, _, _ = make_agent(src)
    assert wait_for(lambda: has_frame(agent))
    assert wait_for(lambda: agent.buffer.status() == "offline", timeout=15)
    assert agent.capture_once(1_700_000_000) is None
    assert agent.counters["skipped_no_frame"] == 1 and png_files(agent) == []


@needs_ffmpeg
def test_frozen_feed_is_flagged_as_duplicate(tmp_path, make_agent):
    noise = Image.effect_noise((640, 360), 80).convert("RGB")
    still = tmp_path / "noise.jpg"
    noise.save(still, quality=90)
    agent, _, _ = make_agent(still_source(still))
    assert wait_for(lambda: has_frame(agent))
    first = agent.capture_once(1_700_000_000)
    time.sleep(0.4)
    second = agent.capture_once(1_700_000_300)
    assert "duplicate_frame" not in first["flags"]
    assert "duplicate_frame" in second["flags"] and second["severity"] == "fail"
    assert agent.counters["flagged"] >= 1
    assert len(png_files(agent)) == 2  # flagged images are kept, never deleted


@needs_ffmpeg
def test_live_feed_changes_between_captures_so_no_duplicate_flag(make_agent):
    agent, _, _ = make_agent(LIVE)
    assert wait_for(lambda: has_frame(agent))
    agent.capture_once(1_700_000_000)
    time.sleep(0.5)
    second = agent.capture_once(1_700_000_300)
    assert "duplicate_frame" not in second["flags"]


# ── upload verification ───────────────────────────────────────────────────
@needs_ffmpeg
def test_upload_verifies_marks_logs_and_keeps_local_copy(make_agent):
    agent, remote, sheet = make_agent(LIVE, keep_local_days=3)
    assert wait_for(lambda: has_frame(agent))
    agent.capture_once(1_700_000_000)
    assert agent.upload_pending() == 0
    png = png_files(agent)[0]
    base = png[:-4]
    assert os.path.exists(base + ".uploaded") and os.path.exists(base + ".logged")
    folders = {f for f, _ in remote.copies}
    assert any(f.endswith("/meta") for f in folders) and any(f.endswith("/originals") for f in folders)
    assert len(sheet.rows) == 1 and sheet.rows[0]["camera_id"] == "cam1"
    agent.prune()
    assert os.path.exists(png)  # still inside keep_local_days


@needs_ffmpeg
def test_corrupt_upload_keeps_local_file_and_retries(make_agent):
    agent, remote, sheet = make_agent(LIVE)
    assert wait_for(lambda: has_frame(agent))
    agent.capture_once(1_700_000_000)
    remote.corrupt = True
    assert agent.upload_pending() == 1
    png = png_files(agent)[0]
    assert os.path.exists(png) and not os.path.exists(png[:-4] + ".uploaded")
    assert sheet.rows == [] and agent.counters["upload_failed"] >= 1
    remote.corrupt = False
    assert agent.upload_pending() == 0
    assert os.path.exists(png[:-4] + ".uploaded")


@needs_ffmpeg
def test_offline_upload_is_retried_later(make_agent):
    agent, remote, _ = make_agent(LIVE)
    assert wait_for(lambda: has_frame(agent))
    agent.capture_once(1_700_000_000)
    remote.offline = True
    assert agent.upload_pending() == 1
    remote.offline = False
    assert agent.upload_pending() == 0


@needs_ffmpeg
def test_sheet_failure_is_retried_without_reuploading(make_agent):
    agent, remote, sheet = make_agent(LIVE)
    assert wait_for(lambda: has_frame(agent))
    agent.capture_once(1_700_000_000)
    sheet.fail = True
    agent.upload_pending()
    png = png_files(agent)[0]
    assert os.path.exists(png[:-4] + ".uploaded") and not os.path.exists(png[:-4] + ".logged")
    copies_before = len(remote.copies)
    sheet.fail = False
    agent.upload_pending()
    assert os.path.exists(png[:-4] + ".logged") and len(remote.copies) == copies_before


@needs_ffmpeg
def test_prune_removes_only_verified_and_logged_files_past_retention(make_agent):
    agent, remote, sheet = make_agent(LIVE, keep_local_days=1)
    assert wait_for(lambda: has_frame(agent))
    agent.capture_once(1_700_000_000)
    agent.capture_once(1_700_000_300)
    pngs = sorted(png_files(agent))
    # first image verified+logged and old; second never uploaded
    agent.upload_pending()
    os.remove(pngs[1][:-4] + ".uploaded")
    old = time.time() - 3 * 86400
    os.utime(pngs[0][:-4] + ".uploaded", (old, old))
    agent.prune()
    assert not os.path.exists(pngs[0])
    assert os.path.exists(pngs[1])


# ── health ────────────────────────────────────────────────────────────────
@needs_ffmpeg
def test_health_reports_ok_stale_and_offline(make_agent):
    agent, _, _ = make_agent(LIVE, stale_after_sec=2)
    app = capture_agent.create_app(agent)
    client = app.test_client()
    assert wait_for(lambda: has_frame(agent))
    h = client.get("/health").get_json()
    assert h["status"] == "ok" and h["frame_age_sec"] < 2 and h["camera_id"] == "cam1"
    assert client.get("/health").headers["Access-Control-Allow-Origin"] == "*"
    assert client.get("/snapshot").status_code == 200
    agent.buffer._mono -= 30
    h = client.get("/health").get_json()
    assert h["status"] == "stale"
    assert client.get("/snapshot").status_code == 503
    agent.buffer._set_frame(None)
    assert client.get("/health").get_json()["status"] == "offline"


@needs_ffmpeg
def test_health_exposes_last_capture_and_next_slot(make_agent):
    agent, _, _ = make_agent(LIVE)
    assert wait_for(lambda: has_frame(agent))
    agent.capture_once(1_700_000_000)
    h = agent.health()
    assert h["last_capture"]["status"] == "saved"
    assert h["next_capture_epoch"] % agent.cfg["interval_sec"] == 0
    assert h["counters"]["saved"] == 1

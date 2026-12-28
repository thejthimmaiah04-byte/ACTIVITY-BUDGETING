"""The failures that cost real data, and the steps that must follow each one."""
import csv
import glob
import io
import json
import os
import random
import shutil
import socket
import subprocess
import threading
import time
from datetime import datetime, timedelta

import pytest
from PIL import Image

import alerts
import audit_duplicates
import capture_agent
import clock_reader
import faults
import qa
from conftest import needs_ffmpeg, wait_for
from guard import FrameGuard
from state import StateStore

LIVE = ["-re", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=10"]
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def pngs(agent):
    return sorted(glob.glob(os.path.join(agent.cfg["capture_dir"], "*", "*.png")))


def rows(agent):
    out = []
    for p in glob.glob(os.path.join(agent.cfg["qa_dir"], "*.csv")):
        with open(p, newline="", encoding="utf-8") as f:
            out += list(csv.DictReader(f))
    return out


class FakeWatcher:
    configured = True

    def __init__(self):
        self.sent = []

    def queue(self, payload):
        self.sent.append(payload)

    def queued(self):
        return []

    @property
    def subjects(self):
        return [p["subject"].split(": ", 1)[1] for p in self.sent]


# ── scenes with a burned-in clock, drawn with the camera's own font ───────
random.seed(4)
SCENE = Image.effect_noise((2304, 1296), 60)


def picture(clock, noise=0.0, scene=SCENE, rotated=True):
    img = scene.copy()
    if noise:
        img = Image.blend(img, Image.effect_noise(img.size, 60), noise)
    strip = Image.new("L", (clock_reader.CELL_W * clock_reader.CELLS, clock_reader.CELL_H), 150)
    font = clock_reader._load_font()
    for pos, digit in zip(clock_reader.DIGIT_CELLS, clock.strftime("%Y%m%d%H%M%S")):
        for value, points in zip((255, 20), font[digit]):
            for i in points:
                strip.putpixel((pos * clock_reader.CELL_W + i % clock_reader.CELL_W, i // clock_reader.CELL_W), value)
    if rotated:
        img.paste(strip.rotate(180), clock_reader.clock_box(img.size, True)[:2])
    else:
        img.paste(strip, (0, 0))
    return img


def as_jpeg(img):
    out = io.BytesIO()
    img.convert("RGB").save(out, "JPEG", quality=92)
    return out.getvalue()


T0 = datetime(2026, 12, 9, 0, 45, 7)


@pytest.mark.parametrize("rotated", [True, False])
def test_clock_is_read_from_the_picture(rotated):
    for when in (T0, datetime(2027, 3, 18, 23, 59, 46)):
        assert clock_reader.read_clock(picture(when, rotated=rotated), rotated) == when


def test_unreadable_clock_is_none_not_a_guess():
    assert clock_reader.read_clock(SCENE, True) is None
    assert clock_reader.read_clock(Image.new("L", (640, 480)), True) is None


# ── what counts as a new picture ──────────────────────────────────────────
@pytest.fixture
def guard(tmp_path):
    return lambda: FrameGuard(StateStore(str(tmp_path / "s" / "state.json")), str(tmp_path / "s"), True, 0.5)


def judge(g, img, now, accept=True):
    raw = as_jpeg(img)
    gray = Image.open(io.BytesIO(raw)).convert("L")
    v = g.check(gray, qa.sha256_bytes(raw), qa.compute_metrics(gray), now)
    if accept and not v.reject:
        g.accept(raw, gray, qa.sha256_bytes(raw), v, now, now)
    return v


def test_a_motionless_animal_is_never_rejected(guard):
    g = guard()
    for i in range(4):   # identical scene, only camera noise and the clock differ
        t = T0 + timedelta(minutes=5 * i)
        v = judge(g, picture(t, noise=0.06), t.timestamp())
        assert v.reject is None, (i, v.change)
        assert i == 0 or 0.5 < v.change < 6


def test_repeated_picture_is_rejected_even_after_a_restart(guard):
    img = picture(T0)
    assert judge(guard(), img, T0.timestamp()).reject is None
    assert judge(guard(), img, T0.timestamp() + 300).reject == "duplicate_frame"   # new objects, same disk


def test_stopped_clock_is_rejected_even_if_the_bytes_differ(guard):
    g = guard()
    judge(g, picture(T0), T0.timestamp())
    assert judge(g, picture(T0, noise=0.1), T0.timestamp() + 300).reject == "clock_stopped"


def test_frozen_picture_with_a_running_clock_is_rejected(guard):
    g = guard()
    judge(g, picture(T0), T0.timestamp())
    later = T0 + timedelta(minutes=5)
    assert judge(g, picture(later), later.timestamp()).reject == "frozen_picture"


def test_black_picture_is_not_called_frozen(guard):
    g, black = guard(), Image.new("L", (2304, 1296), 0)
    judge(g, picture(T0, scene=black), T0.timestamp())
    later = T0 + timedelta(minutes=5)
    assert judge(g, picture(later, scene=black), later.timestamp()).reject is None


def test_lag_behind_the_pi_clock_is_measured(guard):
    assert judge(guard(), picture(T0), T0.timestamp() + 76).lag == 76


# ── a stream that goes silent without closing (18 Nov and 9 Dec 2026) ─────
class HangingCamera:
    """First connection sends a few seconds of video, then nothing, but stays open."""

    def __init__(self, tmp_path):
        self.clips = []
        for i, src in enumerate(("testsrc2", "mandelbrot")):
            path = str(tmp_path / f"c{i}.mjpeg")
            subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", f"{src}=size=640x360:rate=10",
                            "-t", "20", "-f", "mjpeg", path], check=True)
            with open(path, "rb") as f:
                self.clips.append(f.read())
        self.connections = 0
        self.server = socket.create_server(("127.0.0.1", 0))
        self.url = f"tcp://127.0.0.1:{self.server.getsockname()[1]}"
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            self.connections += 1
            threading.Thread(target=self.feed, args=(conn, self.connections), daemon=True).start()

    def feed(self, conn, n):
        clip = self.clips[0 if n == 1 else 1]
        step = len(clip) // 200
        try:
            for i in range(40 if n == 1 else 200):
                conn.sendall(clip[i * step:(i + 1) * step])
                time.sleep(0.1)
            time.sleep(120)
        except OSError:
            pass


@needs_ffmpeg
def test_silent_hang_saves_no_copy_reconnects_and_fills_the_slot(tmp_path, make_agent):
    cam = HangingCamera(tmp_path)
    agent, _, _ = make_agent(["-probesize", "32", "-analyzeduration", "0", "-f", "mjpeg", "-framerate", "10", "-i", cam.url], stale_after_sec=2,
                             watchdog_sec=5, reconnect_delay_sec=1, retry_every_sec=1, retry_window_sec=40)
    assert wait_for(lambda: agent.buffer.latest()[0] is not None)
    slot = int(time.time()) - 300
    assert agent.capture_once(slot)
    assert wait_for(lambda: agent.buffer.status() == "stale", timeout=15)
    result = agent.capture_slot(int(time.time()))
    assert result, "the slot must be filled with a new picture"
    assert cam.connections >= 2
    files = pngs(agent)
    assert len(files) == 2 and len({qa.sha256_file(p) for p in files}) == 2
    assert "skipped_stale" in {r["status"] for r in rows(agent)}
    assert agent.faults.fault is None and agent.counters["lost_slots"] == 0
    cam.server.close()


@needs_ffmpeg
def test_camera_that_stays_frozen_loses_the_slot_and_saves_nothing(tmp_path, make_agent):
    still = tmp_path / "still.jpg"
    Image.effect_noise((640, 360), 80).convert("RGB").save(still)
    agent, _, _ = make_agent(["-re", "-loop", "1", "-i", str(still)], retry_every_sec=1, retry_window_sec=3)
    agent.watcher = FakeWatcher()
    assert wait_for(lambda: agent.buffer.latest()[0] is not None)
    agent.capture_once(int(time.time()) - 300)
    assert agent.capture_slot(int(time.time())) is None
    assert len(pngs(agent)) == 1 and agent.counters["lost_slots"] == 1
    assert [r["status"] for r in rows(agent)] == ["saved", "rejected_duplicate_frame"]   # retries logged once
    agent.repair()
    assert agent.watcher.subjects == ["no new pictures"]
    body = agent.watcher.sent[0]["body"]
    assert "duplicate" in body and "Last good picture" in body and "What to check" in body


@needs_ffmpeg
def test_existing_picture_is_never_overwritten(make_agent):
    agent, _, _ = make_agent(LIVE)
    assert wait_for(lambda: agent.buffer.latest()[0] is not None)
    assert agent.capture_once(1_700_000_000)
    before = qa.sha256_file(pngs(agent)[0])
    time.sleep(0.5)
    assert agent.capture_once(1_700_000_000) is None
    assert qa.sha256_file(pngs(agent)[0]) == before and agent.last_capture["status"] == "saved"


@needs_ffmpeg
def test_damaged_stream_is_noticed_and_picture_is_flagged(tmp_path, make_agent):
    good, bad = tmp_path / "g.h264", tmp_path / "b.h264"
    made = subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=10",
                           "-t", "20", "-c:v", "libx264", "-g", "20", str(good)])
    if made.returncode:
        pytest.skip("no H.264 encoder")
    data = bytearray(good.read_bytes())
    for i in range(3000, len(data), 1500):
        data[i] ^= 0x5A
    bad.write_bytes(data)
    agent, _, _ = make_agent(["-re", "-f", "h264", "-framerate", "10", "-i", str(bad)])
    assert wait_for(lambda: agent.buffer.damaged() and agent.buffer.latest()[0] is not None)
    assert agent.capture_once(1_700_000_000, tolerate=False) is None
    assert rows(agent)[-1]["status"] == "retry_damaged"
    assert wait_for(lambda: agent.buffer.damaged())
    assert "damaged_picture" in agent.capture_once(1_700_000_000)["flags"]   # late in the slot: kept, flagged


def lagging(agent, lag):
    real = agent.guard.check

    def check(*a):
        v = real(*a)
        v.lag = lag[0]
        return v
    agent.guard.check = check


@needs_ffmpeg
def test_late_picture_reconnects_once_and_slow_growth_is_noticed(make_agent):
    agent, _, _ = make_agent(LIVE, reconnect_delay_sec=1, retry_every_sec=1, retry_window_sec=30)
    lag = [20]
    lagging(agent, lag)
    assert wait_for(lambda: agent.buffer.latest()[0] is not None)
    now = int(time.time())
    assert agent.capture_once(now - 600, tolerate=False)
    lag[0] = 45                     # grew by less than the limit since last time, but is over it
    real = agent.buffer.reconnect

    def reconnect():
        lag[0] = 2
        real()
    agent.buffer.reconnect = reconnect
    saved = agent.capture_slot(now)
    assert saved["clock_lag_sec"] == 2 and "late_picture" not in saved["flags"]


@needs_ffmpeg
def test_wrong_camera_clock_does_not_block_pictures(make_agent):
    agent, _, _ = make_agent(LIVE)
    lagging(agent, [500])
    assert wait_for(lambda: agent.buffer.latest()[0] is not None)
    assert "late_picture" in agent.capture_once(1_700_000_000)["flags"]
    time.sleep(0.5)
    assert agent.capture_once(1_700_000_300, tolerate=False)     # now known, so no more reconnecting


def run_schedule(tmp_path, monkeypatch, pauses):
    """Run the real scheduler on a simulated clock. pauses: {slot: seconds lost right after it}."""
    base = 1_800_000_000

    class Clock:
        now = base + 5.0

        def time(self):
            return self.now
        monotonic = time
    clock, ticks, saved = Clock(), [0], []
    agent = capture_agent.Agent(capture_agent.load_config({
        "enclosure": "T-1", "camera_id": "cam1", "port": 1, "capture_dir": str(tmp_path), "gdrive_root": "R",
        "ffmpeg_input_args": LIVE}))

    def wait(seconds):
        clock.now += seconds
        ticks[0] += 1

    def capture(slot, tolerate=True):
        saved.append((slot - base, clock.now - slot))
        clock.now += pauses.get(slot - base, 0)
        return {"ok": True}
    monkeypatch.setattr(agent.stop_event, "wait", wait)
    monkeypatch.setattr(agent.stop_event, "is_set", lambda: ticks[0] > 2000)
    monkeypatch.setattr(agent, "_wait_for_clock", lambda: None)
    monkeypatch.setattr(agent, "capture_once", capture)
    monkeypatch.setattr(capture_agent, "time", clock)
    agent.run_scheduler()
    return saved


def test_every_slot_is_taken_on_time(tmp_path, monkeypatch):
    saved = run_schedule(tmp_path, monkeypatch, {})
    assert [s for s, _ in saved[:6]] == [300, 600, 900, 1200, 1500, 1800] and all(d < 1 for _, d in saved)


def test_after_a_pause_no_picture_is_filed_under_an_old_slot(tmp_path, monkeypatch):
    saved = run_schedule(tmp_path, monkeypatch, {300: 700, 1200: 290 + 300})
    # 300 + 700 s = 1000: slot 600 is gone, slot 900 can still be taken. 1200 + 590 = 1790: 1500 is too old.
    assert [s for s, _ in saved[:5]] == [300, 900, 1200, 1800, 2100]
    assert all(d <= 255 for _, d in saved)


# ── repair steps ──────────────────────────────────────────────────────────
def test_steps_come_in_order_once_and_survive_a_restart(tmp_path):
    path = str(tmp_path / "state.json")
    t = faults.FaultTracker(StateStore(path))
    t.fail(1000, "skipped_stale")
    assert t.due(1030) == []
    assert t.due(1060) == ["reconnect"]
    assert t.due(1100) == []
    t.lost_slot()
    assert t.due(1255) == ["reconnect", "email", "restart_service"]
    t = faults.FaultTracker(StateStore(path))       # the service has restarted
    assert t.due(1260) == []
    seen = []
    for now in range(1260, 1000 + 1800 + 13 * 3600, 5):
        seen += [(now - 1000, s) for s in t.due(now) if s != "reconnect"]
    assert [s for _, s in seen] == ["reboot_camera", "reboot_camera_again", "urgent", "reminder", "reminder"]
    assert seen[0][0] == 600 and seen[1][0] == seen[2][0] == 1800
    assert t.recovered()["lost"] == 1 and t.fault is None and t.due(10**9) == []


def test_brief_dropout_between_captures_sends_nothing(tmp_path):
    t = faults.FaultTracker(StateStore(str(tmp_path / "s.json")))
    t.fail(1000, "offline")
    t.stream_ok()
    assert t.fault is None
    t.fail(1000, "rejected_duplicate_frame")        # the stream runs, but only repeats itself
    t.stream_ok()
    assert t.fault


def test_clock_set_back_does_not_stall_repair(tmp_path):
    t = faults.FaultTracker(StateStore(str(tmp_path / "s.json")))
    t.fail(50_000, "offline")
    t.due(1000)
    assert "email" in t.due(1301)


@needs_ffmpeg
def test_service_restarts_only_under_systemd_and_after_the_email(make_agent):
    agent, _, _ = make_agent(LIVE)
    agent.watcher, exits = FakeWatcher(), []
    agent.exit_process = lambda code: exits.append((code, list(agent.watcher.subjects)))
    for under in (False, True):
        agent.under_systemd = under
        agent.store.update(fault=None)
        agent.faults.fail(0, "offline")
        agent.repair(301)
    assert exits == [(75, ["no new pictures"] * 2)]


@needs_ffmpeg
def test_gap_from_a_power_cut_is_reported_when_pictures_resume(make_agent):
    agent, _, _ = make_agent(LIVE)
    agent.watcher = FakeWatcher()
    assert wait_for(lambda: agent.buffer.latest()[0] is not None)
    agent.store.update(last_saved_slot=1_700_000_000)
    agent.capture_once(1_700_003_600)
    assert agent.watcher.subjects == ["working again, 11 pictures missing"]
    time.sleep(0.5)
    agent.capture_once(1_700_003_900)
    assert len(agent.watcher.sent) == 1


@needs_ffmpeg
def test_low_disk_alert_is_sent_once_then_resolved(make_agent):
    agent, _, _ = make_agent(LIVE, min_free_mb=10**12)
    agent.watcher = FakeWatcher()
    agent.check_conditions()
    agent.check_conditions()
    assert agent.watcher.subjects == ["SD card nearly full"]
    agent.cfg["min_free_mb"] = 0
    agent.check_conditions()
    assert agent.watcher.subjects[-1] == "resolved: SD card nearly full"


@needs_ffmpeg
def test_full_sd_card_does_not_stop_the_retries(make_agent, monkeypatch):
    agent, _, _ = make_agent(LIVE, retry_every_sec=1, retry_window_sec=20)
    assert wait_for(lambda: agent.buffer.latest()[0] is not None)
    real, state = capture_agent.atomic_write, {"full": True}

    def write(path, data):
        if state["full"]:
            raise OSError(28, "No space left on device")
        real(path, data)
    monkeypatch.setattr(capture_agent, "atomic_write", write)
    monkeypatch.setattr(agent, "_qa_row", lambda *a, **k: write("", b""))
    threading.Timer(3, lambda: (state.update(full=False), monkeypatch.undo())).start()
    assert agent.capture_slot(int(time.time()))


def test_reboot_reports_when_it_is_not_set_up(tmp_path):
    cfg = capture_agent.load_config({"enclosure": "T-1", "camera_id": "cam1", "port": 1, "capture_dir": str(tmp_path),
                                     "gdrive_root": "R", "rtsp_url": "rtsp://u:p@10.0.0.5:554/stream1"})
    assert capture_agent.Agent(cfg).reboot_camera() == "not set up"


def test_alive_needs_both_scheduler_and_monitor(tmp_path):
    cfg = capture_agent.load_config({"enclosure": "T-1", "camera_id": "cam1", "port": 1, "capture_dir": str(tmp_path),
                                     "gdrive_root": "R", "ffmpeg_input_args": LIVE})
    agent = capture_agent.Agent(cfg)
    agent.beats = {"scheduler": time.monotonic(), "monitor": time.monotonic()}
    assert agent.alive()
    agent.beats["scheduler"] -= 100
    assert not agent.alive()


# ── alert delivery ────────────────────────────────────────────────────────
def test_alerts_wait_on_disk_until_the_watcher_confirms(tmp_path):
    replies, bodies = ["<html>sign in</html>", '{"ok":false}', '{"ok":true}', '{"ok":true}'], []

    def run(args, **kw):
        assert "s3cret" not in " ".join(args)
        bodies.append(json.loads(kw["input"]))
        return subprocess.CompletedProcess(args, 0, stdout=replies.pop(0))
    box = str(tmp_path / "outbox")
    w = alerts.Watcher("https://x", "s3cret", box, runner=run)
    w.queue({"subject": "one"})
    w.queue({"subject": "two"})
    assert not w.flush() and not w.flush() and len(w.queued()) == 2
    w = alerts.Watcher("https://x", "s3cret", box, runner=run)     # after a restart
    assert w.flush() and w.queued() == []
    assert [b["subject"] for b in bodies] == ["one", "one", "one", "two"]
    assert bodies[0]["id"] == bodies[2]["id"]                      # so the watcher can drop repeats


def test_corrupt_state_file_starts_clean_and_is_kept(tmp_path):
    p = tmp_path / "state.json"
    p.write_text("{broken")
    assert StateStore(str(p)).data == {} and (tmp_path / "state.json.bad").exists()


@pytest.mark.parametrize("patch", [{"alerts_url": "http://x", "alerts_secret": "s"}, {"alerts_url": "https://x"},
                                   {"retry_window_sec": 300}])
def test_unsafe_config_is_rejected(patch):
    with pytest.raises(capture_agent.ConfigError):
        capture_agent.load_config({"enclosure": "D-4", "camera_id": "cam1", "port": 1, "capture_dir": "x",
                                   "gdrive_root": "R", "ffmpeg_input_args": LIVE, **patch})


def test_audit_finds_freezes_but_not_double_uploads():
    def entry(t, md5):
        return {"Path": f"2026-12-09/D-4-cam2-{t}-2026-12-09.png", "Hashes": {"md5": md5}, "ID": t}
    found = audit_duplicates.find_repeats([entry("01-07", "b"), entry("00-52", "a"), entry("00-57", "b"),
                                           entry("01-02", "b"), entry("00-52", "a")])
    assert [r["time"][-5:] for r in found] == ["01:02", "01:07"] and found[0]["repeats_time"].endswith("00:57")


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_watcher_script():
    r = subprocess.run(["node", os.path.join(ROOT, "tests", "watcher_test.js")], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr

import json
import os
import subprocess
import time

import pytest

import capture_agent
import video
from conftest import FakeRemote, needs_ffmpeg, wait_for

LIVE = ["-re", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=10"]
VIDEO = {"video_drive_root": "VROOT", "video_seconds": 4, "min_free_mb": 0}
SLOT = time.mktime((2026, 1, 2, 10, 5, 0, 0, 0, -1))


@pytest.fixture(scope="module")
def encoded(tmp_path_factory):
    """H.264 files that ffmpeg can copy, as it does with a real camera: one moving, one still."""
    d = tmp_path_factory.mktemp("src")
    out = {}
    for name, src in (("live", "testsrc2=size=640x360:rate=10"), ("still", "color=c=gray:size=640x360:rate=10")):
        p = str(d / f"{name}.ts")
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", src, "-t", "60", "-c:v", "libx264",
                        "-preset", "ultrafast", "-g", "10", "-pix_fmt", "yuv420p", p], check=True)
        out[name] = ["-re", "-i", p]
    return out


def ready(make_agent, tmp_path, source, **kw):
    agent, remote, _ = make_agent(source, **{**VIDEO, **kw})
    agent.video_remote = FakeRemote(tmp_path / "videodrive")
    assert wait_for(lambda: agent.buffer.latest()[0] is not None)
    return agent, remote


@needs_ffmpeg
def test_clip_is_real_video_and_lands_in_enclosure_and_date_folder(make_agent, tmp_path, encoded):
    agent, pictures = ready(make_agent, tmp_path, encoded["live"])
    path = agent.record_slot(SLOT)
    assert os.path.basename(path) == "T-1-cam1-10-05-2026-01-02.mp4"
    times = video.packet_times(path)
    assert 3.5 < times[-1] - times[0] < 5 and len(times) >= 35      # every frame, not a sample
    info = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-of", "json", path],
                                     capture_output=True, text=True).stdout)["streams"]
    assert [(i["codec_name"], i["height"]) for i in info] == [("h264", 360)]
    assert abs(int(info[0]["side_data_list"][0]["rotation"])) == 180
    assert agent.upload_videos() == 0
    assert agent.video_remote.copies == [("V-02/T-1/2026-01-02", "T-1-cam1-10-05-2026-01-02.mp4")]
    assert pictures.copies == []
    agent.upload_videos()
    assert len(agent.video_remote.copies) == 1              # sent once


@needs_ffmpeg
def test_frozen_picture_gives_no_clip(make_agent, tmp_path, encoded):
    agent, _ = ready(make_agent, tmp_path, encoded["still"])
    path = str(tmp_path / "v" / "a.mp4")
    with pytest.raises(video.ClipError, match="frozen"):
        video.record_clip(agent.buffer, agent.cfg["video_buffer_dir"], path, 8)
    assert os.listdir(tmp_path / "v") == []


@needs_ffmpeg
def test_dropped_camera_gives_no_clip_and_is_counted(make_agent, tmp_path, encoded):
    agent, _ = ready(make_agent, tmp_path, encoded["live"])
    agent.buffer.reconnect()
    assert agent.record_slot(SLOT) is None
    assert agent.health()["video"]["lost_in_a_row"] == 1


@needs_ffmpeg
def test_low_space_is_kept_for_pictures(make_agent, tmp_path, encoded):
    agent, _ = ready(make_agent, tmp_path, encoded["live"], min_free_mb=10**9)
    assert agent.record_slot(SLOT) is None
    assert "space" in agent.video["last_error"]


def test_missing_video_data_gives_no_clip(tmp_path):
    class Moving:
        n = 0

        def latest(self):
            self.n += 1
            return str(self.n).encode(), 0

    def no_wait(*_):
        pass
    old, video._wait = video._wait, no_wait
    try:
        with pytest.raises(video.ClipError, match="stopped arriving"):
            video.record_clip(Moving(), str(tmp_path), str(tmp_path / "v" / "a.mp4"), 0.1)
    finally:
        video._wait = old


def test_old_pieces_are_dropped(tmp_path):
    now = int(time.time())
    for age in (5, video.KEEP_SEC + 5):
        (tmp_path / time.strftime(video.NAME, time.localtime(now - age))).write_bytes(b"x")
    video.drop_old_pieces(str(tmp_path))
    assert [t for t, _ in video.pieces(str(tmp_path))] == [now - 5]


def put_clip(agent):
    day = os.path.join(agent.video_dir, "2026-01-02")
    os.makedirs(day)
    path = os.path.join(day, "a.mp4")
    with open(path, "wb") as f:
        f.write(b"video")
    return path


def test_damaged_upload_is_kept_and_sent_again(make_agent, tmp_path):
    agent, _, _ = make_agent(LIVE, **VIDEO, keep_local_days=0)
    agent.video_remote = FakeRemote(tmp_path / "videodrive")
    path = put_clip(agent)
    agent.video_remote.corrupt = True
    assert agent.upload_videos() == 1 and os.path.exists(path)
    agent.video_remote.corrupt = False
    assert agent.upload_videos() == 0
    time.sleep(0.05)
    agent.upload_videos()
    assert not os.path.exists(path)      # verified, so it may go


def test_clip_stays_on_the_pi_for_keep_local_days(make_agent, tmp_path):
    agent, _, _ = make_agent(LIVE, **VIDEO, keep_local_days=3)
    agent.video_remote = FakeRemote(tmp_path / "videodrive")
    path = put_clip(agent)
    agent.upload_videos()
    assert os.path.exists(path)


@pytest.mark.parametrize("bad", [{"video_drive_root": "https://drive.google.com/x"}, {"video_folder": "a/b"},
                                 {"video_seconds": 200}])
def test_bad_video_settings_are_refused(bad):
    with pytest.raises(capture_agent.ConfigError):
        capture_agent.load_config({"enclosure": "T", "camera_id": "c", "port": 1, "capture_dir": "x", "gdrive_root": "R",
                                   "ffmpeg_input_args": LIVE, **VIDEO, **bad})


def test_each_verified_clip_gets_one_sheet_row(make_agent, tmp_path):
    class Sheet:
        configured, up, rows = True, False, []

        def post(self, row):
            self.rows.append(row)
            return self.up

    agent, _, _ = make_agent(LIVE, **VIDEO)
    agent.video_remote = FakeRemote(tmp_path / "videodrive")
    agent.watcher = Sheet()
    path = put_clip(agent)
    os.rename(path, os.path.join(os.path.dirname(path), "T-1-cam1-10-05-2026-01-02.mp4"))
    agent.upload_videos()                       # the sheet is down: tried again later
    agent.watcher.up = True
    agent.upload_videos()
    agent.upload_videos()
    assert len(agent.watcher.rows) == 2 and len(agent.video_remote.copies) == 1
    row = agent.watcher.rows[-1]
    assert (row["type"], row["timestamp"], row["camera_id"], row["file_id"]) == ("video", "2026-01-02 10:05", "cam1", "FAKEID")


def test_app_can_list_and_play_clips(make_agent):
    agent, _, _ = make_agent(LIVE, **VIDEO)
    client = capture_agent.create_app(agent).test_client()
    assert client.get("/videos").get_json() == {"videos": []}
    day = os.path.join(agent.video_dir, "2026-01-02")
    os.makedirs(day)
    old, new = "T-1-cam1-10-05-2026-01-02.mp4", "T-1-cam1-10-10-2026-01-02.mp4"
    for name in (old, new, new + ".part", old[:-4] + ".uploaded"):
        with open(os.path.join(day, name), "wb") as f:
            f.write(b"0123456789")
    r = client.get("/videos")
    videos = r.get_json()["videos"]
    assert [v["name"] for v in videos] == [new, old] and videos[0]["slot_epoch"] - videos[1]["slot_epoch"] == 300
    assert r.headers["Access-Control-Allow-Origin"] == "*"
    r = client.get("/video/" + new, headers={"Range": "bytes=2-4"})     # iPhones refuse to play without this
    assert (r.status_code, r.data, r.mimetype) == (206, b"234", "video/mp4")
    for bad in ("T-1-cam1-10-15-2026-01-02.mp4", new + ".part", "..%2F..%2Fconfig.json", "state.json"):
        assert client.get("/video/" + bad).status_code == 404

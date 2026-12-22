import os
import shutil
import sys
import time

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "agent"))

import capture_agent  # noqa: E402

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")


class FakeRemote:
    """Stands in for Drive: copies into a temp dir and verifies by content."""

    def __init__(self, root):
        self.root = str(root)
        self.corrupt = False
        self.offline = False
        self.copies = []

    def _dest(self, folder, name):
        d = os.path.join(self.root, *folder.split("/"))
        os.makedirs(d, exist_ok=True)
        return os.path.join(d, name)

    def copy(self, local_path, folder):
        if self.offline:
            return False
        dest = self._dest(folder, os.path.basename(local_path))
        shutil.copyfile(local_path, dest)
        if self.corrupt:
            with open(dest, "ab") as f:
                f.write(b"garbage")
        self.copies.append((folder, os.path.basename(local_path)))
        return True

    def verify(self, local_path, folder):
        dest = os.path.join(self.root, *folder.split("/"), os.path.basename(local_path))
        if not os.path.exists(dest):
            return False
        with open(local_path, "rb") as a, open(dest, "rb") as b:
            return a.read() == b.read()

    def file_id(self, folder, name):
        return "FAKEID"


class FakeSheet:
    def __init__(self):
        self.rows = []
        self.fail = False

    def log(self, payload):
        if self.fail:
            return False
        self.rows.append(payload)
        return True


def wait_for(predicate, timeout=15.0, step=0.1):
    end = time.time() + timeout
    while time.time() < end:
        if predicate():
            return True
        time.sleep(step)
    return False


@pytest.fixture
def make_agent(tmp_path):
    agents = []

    def factory(source_args, **overrides):
        cfg = capture_agent.load_config({
            "enclosure": "T-1", "camera_id": "cam1", "port": 9999,
            "capture_dir": str(tmp_path / "caps"), "gdrive_root": "ROOT",
            "ffmpeg_input_args": source_args,
            "reconnect_delay_sec": 3600,  # a source that ends stays down, so tests are deterministic
            **overrides,
        })
        remote = FakeRemote(tmp_path / "drive")
        sheet = FakeSheet()
        agent = capture_agent.Agent(cfg, remote=remote, sheet=sheet)
        agent.buffer.start()
        agents.append(agent)
        return agent, remote, sheet

    yield factory
    for a in agents:
        a.stop()

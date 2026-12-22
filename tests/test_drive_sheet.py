import json
import os
import time
from types import SimpleNamespace

import capture_agent
from conftest import needs_ffmpeg, wait_for

LIVE = ["-re", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=10"]


class Runner:
    def __init__(self, returncode=0, stdout="", raises=None):
        self.calls = []
        self.returncode = returncode
        self.stdout = stdout
        self.raises = raises

    def __call__(self, args, **kw):
        self.calls.append((args, kw))
        if self.raises:
            raise self.raises
        return SimpleNamespace(returncode=self.returncode, stdout=self.stdout)


# ── Rclone ────────────────────────────────────────────────────────────────
def test_rclone_copy_targets_the_folder_under_the_drive_root():
    run = Runner()
    ok = capture_agent.Rclone("ROOTID", runner=run).copy("/data/2026-01-01/a.png", "images/D-4/2026-01-01")
    args = run.calls[0][0]
    assert ok and args[:2] == ["rclone", "copy"]
    assert "gdrive:images/D-4/2026-01-01" in args
    assert args[args.index("--drive-root-folder-id") + 1] == "ROOTID"


def test_rclone_verify_uses_hash_check_one_way_for_just_that_file():
    run = Runner()
    capture_agent.Rclone("ROOTID", runner=run).verify("/data/2026-01-01/a.png", "images/D-4/2026-01-01")
    args = run.calls[0][0]
    assert args[:2] == ["rclone", "check"]
    assert args[2] == "/data/2026-01-01" and "--one-way" in args
    assert args[args.index("--include") + 1] == "a.png"
    assert "--size-only" not in args  # must compare content, not just size


def test_rclone_failure_and_exceptions_are_false_not_crashes():
    assert capture_agent.Rclone("R", runner=Runner(returncode=1)).verify("/d/a.png", "f") is False
    assert capture_agent.Rclone("R", runner=Runner(returncode=1)).copy("/d/a.png", "f") is False
    assert capture_agent.Rclone("R", runner=Runner(raises=OSError("no rclone"))).verify("/d/a.png", "f") is False


def test_rclone_file_id_lookup():
    listing = json.dumps([{"Name": "a.png", "ID": "abc123"}])
    assert capture_agent.Rclone("R", runner=Runner(stdout=listing)).file_id("f", "a.png") == "abc123"
    assert capture_agent.Rclone("R", runner=Runner(stdout="not json")).file_id("f", "a.png") == ""


# ── SheetLogger ───────────────────────────────────────────────────────────
def test_sheet_logger_is_a_noop_without_a_url():
    run = Runner()
    assert capture_agent.SheetLogger("", runner=run).log({"a": 1}) is True
    assert run.calls == []


def test_sheet_logger_sends_secret_via_stdin_not_command_line():
    run = Runner(stdout='{"ok":true}\n200')
    assert capture_agent.SheetLogger("https://x/exec", "s3cret", runner=run).log({"filename": "a.png"})
    args, kw = run.calls[0]
    assert "s3cret" not in " ".join(args)
    assert json.loads(kw["input"])["secret"] == "s3cret"


def test_sheet_logger_detects_rejection_and_http_errors():
    assert not capture_agent.SheetLogger("https://x", runner=Runner(stdout='{"ok":false}\n200')).log({})
    assert not capture_agent.SheetLogger("https://x", runner=Runner(stdout="denied\n403")).log({})
    assert not capture_agent.SheetLogger("https://x", runner=Runner(returncode=7, stdout="\n000")).log({})
    assert not capture_agent.SheetLogger("https://x", runner=Runner(raises=OSError())).log({})


def test_sheet_logger_accepts_legacy_non_json_200_reply():
    assert capture_agent.SheetLogger("https://x", runner=Runner(stdout="<html>ok</html>\n200")).log({})


# ── prune safety ──────────────────────────────────────────────────────────
@needs_ffmpeg
def test_prune_keeps_files_whose_sheet_row_is_still_pending(make_agent):
    agent, remote, sheet = make_agent(LIVE, keep_local_days=1)
    assert wait_for(lambda: agent.buffer.latest()[0] is not None)
    agent.capture_once(1_700_000_000)
    sheet.fail = True
    agent.upload_pending()
    png = next(p for p in _pngs(agent))
    old = time.time() - 5 * 86400
    os.utime(png[:-4] + ".uploaded", (old, old))
    agent.prune()
    assert os.path.exists(png)  # uploaded and old, but not yet logged: must stay


def _pngs(agent):
    import glob
    return glob.glob(os.path.join(agent.cfg["capture_dir"], "*", "*.png"))

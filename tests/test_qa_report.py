import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "agent"))
import qa_report as q  # noqa: E402


def names(enc, cam, date, slots):
    return [f"{enc}-{cam}-{s}-{date}.png" for s in slots]


def test_288_slots_per_day_at_five_minutes():
    slots = q.expected_slots(300)
    assert len(slots) == 288 and slots[0] == "00-00" and slots[-1] == "23-55"


def test_complete_day_is_100_percent_with_no_gaps():
    res = q.analyze(names("D-4", "cam1", "2026-11-01", q.expected_slots(300)), "D-4", "cam1", "2026-11-01", 300, [])
    assert res["present"] == 288 and res["completeness"] == 1.0 and res["gaps"] == []


def test_missing_slots_are_grouped_into_gaps():
    slots = [s for s in q.expected_slots(300) if s not in ("03-00", "03-05", "03-10", "14-30")]
    res = q.analyze(names("D-4", "cam1", "2026-11-01", slots), "D-4", "cam1", "2026-11-01", 300, [])
    assert res["missing"] == 4
    assert res["gaps"] == [{"from": "03:00", "to": "03:10", "slots": 3},
                           {"from": "14:30", "to": "14:30", "slots": 1}]


def test_other_cameras_and_dates_are_not_counted():
    files = (names("D-4", "cam2", "2026-11-01", q.expected_slots(300))
             + names("D-4", "cam1", "2026-10-31", q.expected_slots(300))
             + ["D-4-cam1-00-00-2026-11-01.json", "readme.txt"])
    res = q.analyze(files, "D-4", "cam1", "2026-11-01", 300, [])
    assert res["present"] == 0 and res["completeness"] == 0.0
    assert res["gaps"] == [{"from": "00:00", "to": "23:55", "slots": 288}]


def test_qa_rows_are_summarised():
    rows = [{"status": "saved", "flags": ""}, {"status": "saved", "flags": "dark|near_identical"},
            {"status": "skipped_stale", "flags": ""}]
    s = q.summarise_qa_rows(rows)
    assert s["attempts"] == 3 and s["status"]["saved"] == 2
    assert s["flags"] == {"dark": 1, "near_identical": 1}


def test_markdown_marks_cameras_below_threshold():
    ok = q.analyze(names("D-4", "cam1", "2026-11-01", q.expected_slots(300)), "D-4", "cam1", "2026-11-01", 300, [])
    bad = q.analyze([], "D-4", "cam2", "2026-11-01", 300, [])
    md = q.render_markdown([ok, bad], 1.0)
    assert "288 / 288" in md and "BELOW TARGET" in md and "00:00 to 23:55" in md


def test_duplicates_and_blank_pictures_do_not_count():
    files = {n: f"h{i}" for i, n in enumerate(names("D-4", "cam2", "2026-12-09", q.expected_slots(300)))}
    for n in names("D-4", "cam2", "2026-12-09", ["01-05", "01-10"]):
        files[n] = files["D-4-cam2-01-00-2026-12-09.png"]
    del files["D-4-cam2-05-00-2026-12-09.png"], files["D-4-cam2-06-00-2026-12-09.png"]
    rows = [{"time_local": "2026-12-09T02:00:00+05:30", "status": "saved", "severity": "fail", "flags": "flat"},
            {"time_local": "2026-12-09T05:00:00+05:30", "status": "skipped_stale", "severity": "fail", "flags": ""}]
    res = q.analyze(files, "D-4", "cam2", "2026-12-09", 300, rows)
    assert res["present"] == 283 and res["duplicates"] == 2
    assert res["causes"]["01-05"] == "duplicate of 01:00" and "flat" in res["causes"]["02-00"]
    assert "stopped sending" in res["causes"]["05-00"] and "not running" in res["causes"]["06-00"]
    assert "BELOW TARGET" in q.render_markdown([res], 1.0)
    sent = q.watcher_report([res], "2026-12-09")
    assert sent["cameras"][0]["valid"] == 283 and sent["cameras"][0]["gaps"][0] == "01:05 to 01:10"

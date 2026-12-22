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
    md = q.render_markdown([ok, bad], 0.95)
    assert "288 / 288" in md and "BELOW THRESHOLD" in md and "00:00 to 23:55" in md

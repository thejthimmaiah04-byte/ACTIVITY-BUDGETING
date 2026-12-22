#!/usr/bin/env python3
"""Daily QA report: what should be on Drive for a given day, versus what is.

For each camera it lists the Drive folder, compares the capture slots found
against the 24 h schedule, lists the gaps, and summarises the per-image QA flags
from the agent's local QA log. Exit status is 1 when a camera falls below the
completeness threshold so a systemd timer or cron job shows up as failed.

Usage: qa_report.py --config cam1.json --config cam2.json [--date YYYY-MM-DD]
"""
import argparse
import csv
import json
import os
import re
import subprocess
import sys
from collections import Counter
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from capture_agent import load_config, Rclone, log  # noqa: E402


def expected_slots(interval_sec):
    return [f"{t // 3600:02d}-{(t % 3600) // 60:02d}" for t in range(0, 86400, int(interval_sec))]


def present_slots(names, enclosure, camera_id, date):
    pat = re.compile(rf"^{re.escape(enclosure)}-{re.escape(camera_id)}-(\d{{2}})-(\d{{2}})-{re.escape(date)}\.png$")
    found = set()
    for n in names:
        m = pat.match(n)
        if m:
            found.add(f"{m.group(1)}-{m.group(2)}")
    return found


def find_gaps(missing, expected):
    """Group missing slots into contiguous runs, in schedule order."""
    index = {s: i for i, s in enumerate(expected)}
    runs, run = [], []
    for slot in sorted(missing, key=index.get):
        if run and index[slot] == index[run[-1]] + 1:
            run.append(slot)
        else:
            if run:
                runs.append(run)
            run = [slot]
    if run:
        runs.append(run)
    return [{"from": r[0].replace("-", ":"), "to": r[-1].replace("-", ":"), "slots": len(r)} for r in runs]


def summarise_qa_rows(rows):
    status = Counter(r.get("status", "") for r in rows)
    flags = Counter()
    for r in rows:
        for f in filter(None, (r.get("flags") or "").split("|")):
            flags[f] += 1
    return {"attempts": len(rows), "status": dict(status), "flags": dict(flags)}


def analyze(names, enclosure, camera_id, date, interval_sec, qa_rows):
    expected = expected_slots(interval_sec)
    present = present_slots(names, enclosure, camera_id, date)
    missing = [s for s in expected if s not in present]
    return {
        "enclosure": enclosure, "camera_id": camera_id, "date": date,
        "expected": len(expected), "present": len(present & set(expected)), "missing": len(missing),
        "completeness": round(len(present & set(expected)) / len(expected), 4),
        "gaps": find_gaps(missing, expected),
        "qa": summarise_qa_rows(qa_rows),
    }


def render_markdown(results, threshold):
    lines = ["# EthoGrid daily QA report", ""]
    for r in results:
        pct = r["completeness"] * 100
        verdict = "OK" if r["completeness"] >= threshold else "BELOW THRESHOLD"
        lines += [f"## {r['enclosure']} {r['camera_id']} - {r['date']}", "",
                  f"- Images on Drive: **{r['present']} / {r['expected']}** ({pct:.1f}%) - {verdict}",
                  f"- Capture attempts logged: {r['qa']['attempts']}  {r['qa']['status'] or ''}",
                  f"- QA flags: {r['qa']['flags'] or 'none'}"]
        if r["gaps"]:
            lines.append("- Gaps:")
            lines += [f"  - {g['from']} to {g['to']} ({g['slots']} missing)" for g in r["gaps"]]
        lines.append("")
    return "\n".join(lines)


def read_qa_csv(qa_dir, enclosure, camera_id, date):
    path = os.path.join(qa_dir, f"{enclosure}-{camera_id}-{date}.csv")
    if not os.path.exists(path):
        return []
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def list_drive_names(cfg, date):
    folder = f"images/{cfg['enclosure']}/{date}"
    r = subprocess.run(["rclone", "lsf", f"gdrive:{folder}", "--drive-root-folder-id", cfg["gdrive_root"],
                        "--files-only"], capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        raise RuntimeError(f"rclone lsf failed for {folder}")
    return [n.strip() for n in r.stdout.splitlines() if n.strip()]


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", action="append", required=True)
    ap.add_argument("--date", default=(datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d"))
    ap.add_argument("--min-completeness", type=float, default=0.95)
    ap.add_argument("--out-dir", default=None)
    args = ap.parse_args(argv)

    results, failed = [], False
    for path in args.config:
        cfg = load_config(path)
        try:
            names = list_drive_names(cfg, args.date)
        except Exception as exc:
            log(f"[qa] {cfg['enclosure']} {cfg['camera_id']}: {exc}")
            failed = True
            continue
        res = analyze(names, cfg["enclosure"], cfg["camera_id"], args.date, cfg["interval_sec"],
                      read_qa_csv(cfg["qa_dir"], cfg["enclosure"], cfg["camera_id"], args.date))
        results.append(res)
        if res["completeness"] < args.min_completeness:
            failed = True

    report = render_markdown(results, args.min_completeness)
    print(report)
    if results:
        out_dir = args.out_dir or os.path.join(load_config(args.config[0])["qa_dir"], "reports")
        os.makedirs(out_dir, exist_ok=True)
        stem = f"{results[0]['enclosure']}-{args.date}-qa-report"
        with open(os.path.join(out_dir, stem + ".md"), "w", encoding="utf-8") as f:
            f.write(report)
        with open(os.path.join(out_dir, stem + ".json"), "w", encoding="utf-8") as f:
            json.dump(results, f, indent=2)
        cfg0 = load_config(args.config[0])
        rc = Rclone(cfg0["gdrive_root"])
        for ext in (".md", ".json"):
            rc.copy(os.path.join(out_dir, stem + ext), f"images/{cfg0['enclosure']}/{args.date}/qa")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

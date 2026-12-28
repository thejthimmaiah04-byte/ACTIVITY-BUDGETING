#!/usr/bin/env python3
"""Daily QA report: what should be on Drive for a given day, versus what is.

Only distinct, valid pictures count. A picture whose content is identical to an
earlier one is a duplicate and counts as missing, whatever its filename says.
Each missing slot is listed with its cause from the agent's QA log. The result
goes to the watcher for the 08:00 email. Exit status is 1 below the target
(100% by default) so the systemd unit shows up as failed.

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

from alerts import Watcher  # noqa: E402
from capture_agent import Agent, load_config, Rclone, log  # noqa: E402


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


def row_slot(row):
    m = re.search(r"T(\d{2}):(\d{2})", row.get("time_local") or "")
    return f"{m.group(1)}-{m.group(2)}" if m else None


def find_invalid(names, enclosure, camera_id, date, qa_rows):
    """Slots that have a file which must not be counted, with the reason."""
    invalid, first_with = {}, {}
    if isinstance(names, dict):
        for name in sorted(names):
            slot = next(iter(present_slots([name], enclosure, camera_id, date)), None)
            if slot is None or not names[name]:
                continue
            if names[name] in first_with:
                invalid[slot] = f"duplicate of {first_with[names[name]].replace('-', ':')}"
            else:
                first_with[names[name]] = slot
    for r in qa_rows:
        if r.get("status") == "saved" and r.get("severity") == "fail":
            invalid.setdefault(row_slot(r), "unusable picture: " + (r.get("flags") or "").replace("|", ", "))
    return invalid


def analyze(names, enclosure, camera_id, date, interval_sec, qa_rows):
    """names: file names, or {file name: content hash} to detect duplicates."""
    expected = expected_slots(interval_sec)
    invalid = find_invalid(names, enclosure, camera_id, date, qa_rows)
    on_drive = present_slots(names, enclosure, camera_id, date)
    present = on_drive - set(invalid)
    missing = [s for s in expected if s not in present]
    last = {row_slot(r): r.get("status", "") for r in qa_rows}
    causes = {}
    for s in missing:
        status = last.get(s)
        if s in invalid:
            causes[s] = invalid[s]
        elif status == "saved":
            causes[s] = "taken, but not on Google Drive yet"
        elif status:
            causes[s] = Agent.REASONS.get(status, status.replace("_", " "))
        else:
            causes[s] = "the Raspberry Pi or its service was not running"
    return {
        "causes": causes, "duplicates": sum(c.startswith("duplicate") for c in causes.values()),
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
        verdict = "OK" if r["completeness"] >= threshold else "BELOW TARGET"
        lines += [f"## {r['enclosure']} {r['camera_id']} - {r['date']}", "",
                  f"- Distinct valid images on Drive: **{r['present']} / {r['expected']}** ({pct:.1f}%) - {verdict}",
                  f"- Capture attempts logged: {r['qa']['attempts']}  {r['qa']['status'] or ''}",
                  f"- QA flags: {r['qa']['flags'] or 'none'}"]
        if r["gaps"]:
            lines.append("- Gaps:")
            lines += [f"  - {g['from']} to {g['to']} ({g['slots']} missing)" for g in r["gaps"]]
            lines.append("- Every missing slot:")
            lines += [f"  - {s.replace('-', ':')}: {c}" for s, c in r["causes"].items()]
        lines.append("")
    return "\n".join(lines)


def read_qa_csv(qa_dir, enclosure, camera_id, date):
    path = os.path.join(qa_dir, f"{enclosure}-{camera_id}-{date}.csv")
    if not os.path.exists(path):
        return []
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def watcher_report(results, date):
    cams = []
    for r in results:
        top = Counter(r["causes"].values()).most_common(3)
        cams.append({"camera": f"{r['enclosure']} {r['camera_id']}", "valid": r["present"], "expected": r["expected"],
                     "duplicates": r["duplicates"], "gaps": [f"{g['from']} to {g['to']}" for g in r["gaps"][:10]],
                     "causes": [f"{c} ({n})" for c, n in top]})
    return {"type": "report", "date": date, "cameras": cams}


def list_drive_files(cfg, date):
    """{file name: content hash} for one day."""
    folder = f"images/{cfg['enclosure']}/{date}"
    r = subprocess.run(["rclone", "lsjson", f"gdrive:{folder}", "--drive-root-folder-id", cfg["gdrive_root"],
                        "--files-only", "--hash"], capture_output=True, text=True, timeout=180)
    if r.returncode != 0:
        raise RuntimeError(f"rclone lsjson failed for {folder}")
    return {f["Name"]: (f.get("Hashes") or {}).get("md5", "") for f in json.loads(r.stdout)}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", action="append", required=True)
    ap.add_argument("--date", default=(datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d"))
    ap.add_argument("--min-completeness", type=float, default=1.0)
    ap.add_argument("--out-dir", default=None)
    args = ap.parse_args(argv)

    results, failed = [], False
    for path in args.config:
        cfg = load_config(path)
        try:
            names = list_drive_files(cfg, args.date)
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
        watcher = Watcher(cfg0["alerts_url"], cfg0["alerts_secret"], os.path.join(out_dir, "outbox"))
        if watcher.configured and not any(watcher.post(watcher_report(results, args.date)) for _ in range(3)):
            log("[qa] the watcher did not accept the report")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

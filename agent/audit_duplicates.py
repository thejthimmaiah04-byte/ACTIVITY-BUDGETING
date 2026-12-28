#!/usr/bin/env python3
"""Lists stored images whose content repeats an earlier image. Changes nothing.

Reads names and content hashes from Drive (no downloads) and writes a CSV of
every repeated image, for quarantine and for marking rows in the Sheet.

Usage: audit_duplicates.py --config cam1.json [--out duplicates.csv]
"""
import argparse
import csv
import json
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from capture_agent import load_config  # noqa: E402

NAME = re.compile(r"(?P<cam>.+)-(?P<h>\d\d)-(?P<m>\d\d)-(?P<d>\d{4}-\d\d-\d\d)\.png$")


def find_repeats(files):
    """files: rclone lsjson entries. Returns rows for each image that repeats an earlier one."""
    images = []
    for f in files:
        m = NAME.match(os.path.basename(f["Path"]))
        md5 = (f.get("Hashes") or {}).get("md5")
        if m and md5:
            images.append((m["cam"], f"{m['d']} {m['h']}:{m['m']}", md5, f["Path"], f.get("ID", "")))
    first, rows = {}, []
    for cam, when, md5, path, fid in sorted(images):
        original = first.setdefault((cam, md5), (when, path))
        if original[0] != when:     # the same minute twice is one image uploaded twice, not a freeze
            rows.append({"camera": cam, "time": when, "file": path, "drive_id": fid,
                         "repeats_time": original[0], "repeats_file": original[1]})
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True)
    ap.add_argument("--out", default="duplicates.csv")
    args = ap.parse_args()
    cfg = load_config(args.config)
    r = subprocess.run(["rclone", "lsjson", f"gdrive:images/{cfg['enclosure']}", "-R", "--files-only", "--hash",
                        "--drive-root-folder-id", cfg["gdrive_root"]], capture_output=True, text=True)
    if r.returncode != 0:
        print("rclone could not list the images")
        return 1
    rows = find_repeats(json.loads(r.stdout))
    with open(args.out, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, ["camera", "time", "file", "drive_id", "repeats_time", "repeats_file"])
        w.writeheader()
        w.writerows(rows)
    runs = {}
    for row in rows:
        runs.setdefault((row["camera"], row["repeats_time"]), []).append(row["time"])
    for (cam, original), times in runs.items():
        print(f"{cam}: {len(times)} copies of the {original} image, {times[0]} to {times[-1]}")
    print(f"{len(rows)} repeated images listed in {args.out}. Nothing was changed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

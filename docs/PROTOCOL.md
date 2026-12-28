# Data collection protocol

Fill in every `[ ]` before data is used for analysis, and update the change log whenever something physical changes. Images can only be compared across days if what changed between them is recorded.

## Study

- Purpose: [ ]
- Species / individuals: [ ]
- Enclosure(s): D-4 (add others here)
- Responsible person: [ ]
- Start date: [ ]

## Equipment

| Item | Detail |
| --- | --- |
| Computer | Raspberry Pi 5, host name `ACTIVITY-BUDGETING-02` |
| Cameras | 2 x Tapo WiFi cameras (model: [ ]), firmware: [ ] |
| Camera 1 (`cam1`) | Position / height / angle: [ ]. Mounted upside down, image rotated 180 degrees in software. |
| Camera 2 (`cam2`) | Position / height / angle: [ ]. Mounted upside down, image rotated 180 degrees in software. |
| Lighting | Day/night schedule: [ ]. IR illumination: camera built-in. |
| Reference object in frame | [ ] (a fixed marker lets you detect a moved or bumped camera) |

## Capture settings

- Interval: 300 s, aligned to the clock (:00, :05, :10 ...).
- Stored image: 8-bit greyscale PNG, plus the untouched colour JPEG and a sidecar record per image.
- Resolution: as delivered by the camera stream (see `width`/`height` in each sidecar).
- A capture is skipped, never faked, if the feed is frozen or offline. Skipped slots appear as gaps in the nightly report.
- Time zone: IST (UTC+05:30). Timestamps in filenames are local time.

## Routine checks

| When | Check | Where |
| --- | --- | --- |
| Daily | The 08:00 email says 288 of 288 for each camera. If no email arrives, check the watcher | Email; full report in `images/<enclosure>/<date>/qa/` |
| Daily | App shows both cameras Live and no warning mark beside "Last capture" | EthoGrid app |
| Weekly | Open a few `originals/` images: lens clean, view unchanged, reference object in place | Drive |
| Weekly | Disk space on the Pi (`df -h`) and `pending_uploads` is 0 | Pi / `/health` |
| After any power cut or network change | Both cameras Live, `ntp_synced` is true | `/health` |

## Exclusion rules (decide before looking at results)

- Exclude images with `severity = fail`.
- Treat `warn` images as usable unless the analysis is brightness-sensitive. State the rule: [ ]
- Target completeness is 100% (288 of 288 per camera per day). Report every gap; do not fill it.
- Exclude periods listed in the change log as "camera moved" or "lens cleaned" from before/after comparisons, or analyse them separately.

## Change log

Record every physical or software change. Software versions are in each sidecar (`agent_version`).

| Date / time (IST) | Change | By |
| --- | --- | --- |
| 2026-10-29 | Camera ID added to filenames (`cam1` / `cam2`) so the two cameras no longer overwrite each other | |
| 2026-10-31 | Both D-4 cameras rotated 180 degrees in software (mounted upside down) | |
| 2026-11-18 00:22 to 13:06 | cam2 frozen. Copies of the 00:21:56 picture were saved from 00:28 to 09:19 (found by file size; confirm with `audit_duplicates.py`), then nothing until 13:06. **Exclude.** | |
| 2026-12-09 00:56 to [restart time] | cam2 frozen. Every image from 01:02 is a copy of the 00:56:11 picture. **Exclude.** | |
| | | |

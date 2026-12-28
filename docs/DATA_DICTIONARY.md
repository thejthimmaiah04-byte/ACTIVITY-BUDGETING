# Data dictionary

What every file and field produced by the capture agent means. Version 2.1.0 of the agent.

## Time

- Captures happen on **wall-clock boundaries**: a 300 s interval means :00, :05, :10 ... on the Pi's clock, so both cameras capture at the same moment.
- Filenames and `captured_local` use the Pi's local time zone (IST, UTC+05:30). `captured_utc` is the same instant in UTC.
- `ntp_synced` in the sidecar and `/health` says whether the Pi's clock was NTP-synchronised. `false` means timestamps may be off and should be treated with suspicion.

## Google Drive layout

```
images/<enclosure>/<YYYY-MM-DD>/
    <enclosure>-<camera>-<HH-MM>-<YYYY-MM-DD>.png      greyscale image (the analysis image)
    originals/<same name>.jpg                          untouched colour frame, as received from the camera
    meta/<same name>.json                              sidecar record (below)
    qa/<enclosure>-<camera>-<date>.csv                 per-attempt QA log
    qa/<enclosure>-<date>-qa-report.md / .json         nightly completeness report
```

Example: `images/D-4/2026-11-02/D-4-cam1-14-35-2026-11-02.png`.

## Videos

Under the Drive folder set as `video_drive_root`:

```
V-02/<enclosure>/<YYYY-MM-DD>/<enclosure>-<camera>-<HH-MM>-<YYYY-MM-DD>.mp4
```

One 30 s clip per camera every 5 minutes, starting at the same moment as the picture: the camera's own video, not re-encoded, at its full size and frame rate, no sound. The 180 degree turn is stored as an instruction that players follow; software that ignores it shows the clip upside down. A clip can begin a few seconds before the slot, because video can only be cut at a key frame. A clip in which the picture stood still for 4 s, data is missing, or the camera dropped, is discarded and recorded again within the slot. If that also fails there is no clip for that slot. Uploads are hash-verified and local copies are kept `keep_local_days`. Recording pauses when the SD card is low, to keep the space for pictures.

## Images

| File | Content |
| --- | --- |
| `.png` | 8-bit greyscale, lossless, converted from the colour frame. Rotated 180 degrees when the camera is mounted upside down (`rotation_deg` in the sidecar). |
| `originals/.jpg` | The exact JPEG the camera pipeline produced (RGB). Never re-encoded. Kept so analyses that need colour are not impossible. |

The camera's own burned-in clock overlay is part of the image. It is the independent time reference for checking the filename.

## Sidecar (`meta/*.json`)

| Field | Meaning |
| --- | --- |
| `filename`, `original` | Names of the PNG and the colour JPEG. |
| `enclosure`, `camera_id` | e.g. `D-4`, `cam1`. |
| `captured_local`, `captured_utc` | Scheduled capture slot, ISO 8601. |
| `slot_epoch` | The slot as a Unix timestamp. |
| `interval_sec` | Schedule interval in force. |
| `taken_local` | When the frame actually reached the Pi. Later than the slot if the agent had to retry. |
| `slot_delay_sec` | `taken_local` minus the slot, in seconds. |
| `camera_clock` | Time read from the clock burned into the picture, or `null` if it could not be read with certainty. |
| `clock_lag_sec` | How far `camera_clock` is behind `taken_local`. A few seconds is normal. |
| `scene_change` | Mean grey-level difference from the previous saved picture, clock area excluded. Never near 0 for a live camera, even when nothing moves. |
| `frame_age_sec` | Age of the frame when it was taken. Normally under 1 s. Frames older than `stale_after_sec` are never saved. |
| `width`, `height` | Pixels. |
| `rotation_deg` | 180 or 0. Applied before the file was written. |
| `png_sha256`, `original_sha256` | SHA-256 of the PNG and of the colour JPEG. |
| `metrics.mean`, `metrics.std` | Mean and standard deviation of luminance (0-255). |
| `metrics.dhash` | 64-bit difference hash, hex. Compare two captures with Hamming distance. |
| `flags`, `severity` | QA result (below). |
| `agent_version` | Version of the agent that wrote the file. |
| `ntp_synced` | Pi clock sync state at capture time (`true`, `false` or `null` if unknown). |

## QA flags

A flag describes a saved image. A picture that is not new is not saved at all (see the QA log). Nothing already saved is ever deleted because of a flag.

| Flag | Severity | Meaning |
| --- | --- | --- |
| `late_picture` | warn | The picture is more than 30 s behind the Pi's clock even after reconnecting. Use `camera_clock` for its time. |
| `damaged_picture` | warn | The video had decoding errors around this frame, and no clean one came within a minute. |
| `clock_unsynced` | warn | The Pi's clock was not synchronised, so the slot time may be wrong. |
| `flat` | fail | Almost no variation (luminance std-dev below 4): lens blocked, black or white screen. |
| `tiny_file` | fail | Frame under 5 KB, almost certainly corrupt. |
| `dark` | warn | Mean luminance below 12: night/IR failure or covered lens. |
| `overexposed` | warn | Mean luminance above 245. |
| `near_identical` | warn | Perceptually almost the same as the previous capture (dHash distance 2 or less). This is normal for a motionless animal. |

`severity` is `fail` if any fail flag is present, else `warn` if any warn flag is present, else `ok`.

## QA log (`qa/*.csv`)

One row per capture attempt, including attempts where nothing was saved.

| Column | Meaning |
| --- | --- |
| `time_local`, `slot_epoch` | When the slot fell. |
| `status` | `saved`, or why this attempt saved nothing (table below). Repeats of the same reason within a slot are written once, so a slot can have several rows; the last one is the outcome. |
| `flags`, `severity` | As above, `\|`-separated. |
| `frame_age_s` | Frame age at the slot. |
| `mean`, `std`, `dhash` | Image metrics. |
| `raw_sha256` | First 16 hex characters of the colour frame's SHA-256. |
| `png_bytes`, `width`, `height` | PNG size and dimensions. |
| `filename` | The PNG that was (or would have been) written. |
| `taken_local`, `camera_clock`, `clock_lag_s`, `scene_change` | As in the sidecar. |

| Status | Meaning |
| --- | --- |
| `skipped_no_frame` | Camera not connected. |
| `skipped_stale` | No new frame for 10 s. |
| `rejected_duplicate_frame` | Identical to a picture saved in about the last two days. |
| `rejected_clock_stopped` | The camera's clock has not moved since the last saved picture. |
| `rejected_frozen_picture` | The clock runs but the scene has none of the noise a live camera always has. |
| `retry_late`, `retry_damaged` | A real picture, but a better one was tried for first. |
| `error` | Could not be processed or written. |

A slot whose last row is not `saved` has **no image**. That gap is real and is reported in the nightly report. It is not filled in.

## Google Sheet log

One row per image, written after the upload is verified: `timestamp`, `filename`, `file_url`, `enclosure`, `camera_id`.

## Upload guarantee

A local file is removed only after `rclone check` has compared its hash with the copy on Drive, the Sheet row is logged, and `keep_local_days` (default 3) have passed. Until then the Pi keeps the original.

## Live endpoints (per camera)

| Path | Content |
| --- | --- |
| `/stream`, `/stream/medium`, `/stream/low` | MJPEG live view at full, 1280x720 and 640x360. |
| `/snapshot` | Latest frame as JPEG. Returns 503 when the feed is frozen or offline. |
| `/health` | JSON: `status` (`ok`, `stale`, `offline`), `frame_age_sec`, `last_capture`, `counters`, `pending_uploads`, `ntp_synced`, `next_capture_epoch`, `agent_version`. |

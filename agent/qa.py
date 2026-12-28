"""Pure image-QA helpers (no Flask, no ffmpeg) so they are easy to unit test.

None of these functions decide whether to keep an image (guard.py does that).
They only describe it.
"""
import hashlib

from PIL import Image, ImageStat

DARK_MEAN = 12.0       # mean luma below this: night/IR failure or covered lens
BRIGHT_MEAN = 245.0    # mean luma above this: overexposed / washed out
FLAT_STD = 4.0         # luma std-dev below this: blocked lens, black or white frame
NEAR_DUP_BITS = 2      # dHash hamming distance <= this vs previous capture
MIN_BYTES = 5_000      # a real 1080p JPEG frame is far larger than this

FAIL_FLAGS = {"duplicate_frame", "flat", "tiny_file", "decode_error"}
WARN_FLAGS = {"dark", "overexposed", "near_identical", "late_picture", "damaged_picture", "clock_unsynced"}


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def dhash(gray, size=8):
    """64-bit difference hash of a greyscale PIL image, as an int."""
    small = gray.resize((size + 1, size), Image.LANCZOS)
    pixels = getattr(small, "get_flattened_data", small.getdata)
    px = list(pixels())
    bits = 0
    for row in range(size):
        for col in range(size):
            left = px[row * (size + 1) + col]
            right = px[row * (size + 1) + col + 1]
            bits = (bits << 1) | (1 if left > right else 0)
    return bits


def hamming(a, b):
    return bin(a ^ b).count("1")


def compute_metrics(gray):
    stat = ImageStat.Stat(gray)
    return {
        "mean": round(stat.mean[0], 2),
        "std": round(stat.stddev[0], 2),
        "dhash": format(dhash(gray), "016x"),
        "width": gray.width,
        "height": gray.height,
    }


def evaluate(metrics, raw_sha, raw_len, prev):
    """Return the list of QA flags for one capture.

    prev is None or {"raw_sha": str, "dhash": hex str} from the previous saved
    capture. A live Tapo stream burns a clock into every frame, so two captures
    with byte-identical frames mean the feed is frozen.
    """
    flags = []
    if raw_len < MIN_BYTES:
        flags.append("tiny_file")
    if metrics["std"] < FLAT_STD:
        flags.append("flat")
    elif metrics["mean"] < DARK_MEAN:
        flags.append("dark")
    elif metrics["mean"] > BRIGHT_MEAN:
        flags.append("overexposed")
    if prev:
        if prev.get("raw_sha") == raw_sha:
            flags.append("duplicate_frame")
        elif hamming(int(metrics["dhash"], 16), int(prev["dhash"], 16)) <= NEAR_DUP_BITS:
            flags.append("near_identical")
    return flags


def severity(flags):
    if any(f in FAIL_FLAGS for f in flags):
        return "fail"
    if any(f in WARN_FLAGS for f in flags):
        return "warn"
    return "ok"

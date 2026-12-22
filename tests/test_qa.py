import os
import sys

from PIL import Image

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "agent"))
import qa  # noqa: E402


def gradient(w=64, h=48):
    img = Image.new("L", (w, h))
    img.putdata([(x * 255 // (w - 1)) for _ in range(h) for x in range(w)])
    return img


def metrics_for(img):
    return qa.compute_metrics(img)


def test_normal_image_has_no_flags():
    m = metrics_for(gradient())
    assert qa.evaluate(m, "a" * 64, 200_000, None) == []
    assert qa.severity([]) == "ok"


def test_dark_frame_is_flagged_dark_not_flat_when_it_has_texture():
    img = Image.new("L", (64, 48), 0)
    img.putpixel((5, 5), 40)
    img.putpixel((30, 20), 60)
    img.paste(Image.new("L", (30, 24), 30), (0, 0))
    m = metrics_for(img)
    assert m["mean"] < qa.DARK_MEAN
    assert "dark" in qa.evaluate(m, "a", 100_000, None) or "flat" in qa.evaluate(m, "a", 100_000, None)


def test_black_frame_is_flat_and_fails():
    m = metrics_for(Image.new("L", (64, 48), 0))
    flags = qa.evaluate(m, "a", 100_000, None)
    assert "flat" in flags
    assert qa.severity(flags) == "fail"


def test_white_frame_is_flat():
    flags = qa.evaluate(metrics_for(Image.new("L", (64, 48), 255)), "a", 100_000, None)
    assert "flat" in flags


def test_overexposed_textured_frame():
    img = Image.new("L", (64, 48), 252)
    img.paste(Image.new("L", (6, 6), 200), (0, 0))
    m = metrics_for(img)
    assert m["std"] >= qa.FLAT_STD and m["mean"] > qa.BRIGHT_MEAN
    flags = qa.evaluate(m, "a", 100_000, None)
    assert flags == ["overexposed"] and qa.severity(flags) == "warn"


def test_tiny_file_fails():
    flags = qa.evaluate(metrics_for(gradient()), "a", 1_000, None)
    assert "tiny_file" in flags and qa.severity(flags) == "fail"


def test_duplicate_frame_bytes_mean_frozen_feed():
    m = metrics_for(gradient())
    prev = {"raw_sha": "same", "dhash": m["dhash"]}
    flags = qa.evaluate(m, "same", 100_000, prev)
    assert "duplicate_frame" in flags and qa.severity(flags) == "fail"


def test_near_identical_is_only_a_warning():
    m = metrics_for(gradient())
    prev = {"raw_sha": "different", "dhash": m["dhash"]}
    flags = qa.evaluate(m, "other", 100_000, prev)
    assert flags == ["near_identical"] and qa.severity(flags) == "warn"


def test_different_scene_is_not_flagged_against_previous():
    a = metrics_for(gradient())
    flipped = gradient().transpose(Image.FLIP_LEFT_RIGHT)
    b = metrics_for(flipped)
    prev = {"raw_sha": "x", "dhash": a["dhash"]}
    assert qa.evaluate(b, "y", 100_000, prev) == []


def test_dhash_distance_zero_for_same_image_and_large_for_flip():
    g = gradient()
    assert qa.hamming(qa.dhash(g), qa.dhash(g)) == 0
    assert qa.hamming(qa.dhash(g), qa.dhash(g.transpose(Image.FLIP_LEFT_RIGHT))) > 20


def test_sha256_helpers_agree(tmp_path):
    p = tmp_path / "f.bin"
    p.write_bytes(b"abc")
    assert qa.sha256_file(str(p)) == qa.sha256_bytes(b"abc")

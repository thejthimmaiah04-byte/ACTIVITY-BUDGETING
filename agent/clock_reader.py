"""Reads the "YYYY-MM-DD HH:MM:SS" clock a Tapo camera burns into its picture.

The overlay is a fixed-pitch white font with a dark outline in the camera's own
top-left corner. Each digit template marks the pixels that are always white and
the pixels that are always dark; everything else is background and is ignored.
A reading that is not certain is returned as None, never guessed.
"""
import json
import os
from datetime import datetime

from PIL import Image

CELL_W, CELL_H, CELLS = 44, 60, 19
FRAME_W, FRAME_H = 2304, 1296
DIGIT_CELLS = (0, 1, 2, 3, 5, 6, 8, 9, 11, 12, 14, 15, 17, 18)
MIN_SCORE = 0.80   # share of template pixels that must agree
MIN_MARGIN = 0.06  # lead over the second-best digit

_FONT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "clock_font.json")
_font = None


def clock_box(size, rotated):
    """Pixel box of the overlay in a stored image of this size."""
    w, h = size
    bw, bh = round(w * CELL_W * CELLS / FRAME_W), round(h * CELL_H / FRAME_H)
    return (w - bw, h - bh, w, h) if rotated else (0, 0, bw, bh)


def cells(gray, rotated):
    strip = gray.crop(clock_box(gray.size, rotated))
    if rotated:
        strip = strip.rotate(180)
    strip = strip.resize((CELL_W * CELLS, CELL_H), Image.BILINEAR)
    return [strip.crop((i * CELL_W, 0, (i + 1) * CELL_W, CELL_H)).tobytes() for i in range(CELLS)]


def _load_font():
    global _font
    if _font is None:
        with open(_FONT_PATH, encoding="utf-8") as f:
            _font = {d: (t["white"], t["dark"]) for d, t in json.load(f).items()}
    return _font


def _score(cell, template):
    white, dark = template
    return (sum(cell[i] > 190 for i in white) / len(white) + sum(cell[i] < 130 for i in dark) / len(dark)) / 2


def read_clock(gray, rotated):
    """Return the burned-in time as a naive datetime, or None if unsure."""
    if gray.mode != "L" or abs(gray.width / gray.height - FRAME_W / FRAME_H) > 0.02:
        return None
    grid, digits = cells(gray, rotated), []
    for pos in DIGIT_CELLS:
        ranked = sorted(((_score(grid[pos], t), d) for d, t in _load_font().items()), reverse=True)
        if ranked[0][0] < MIN_SCORE or ranked[0][0] - ranked[1][0] < MIN_MARGIN:
            return None
        digits.append(ranked[0][1])
    try:
        return datetime.strptime("".join(digits), "%Y%m%d%H%M%S")
    except ValueError:
        return None

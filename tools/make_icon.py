#!/usr/bin/env python3
"""Draw assets/icon.png (512x512 RGBA speech-bubble glyph) with the Python standard library only.

What it does: paints a rounded speech bubble with a tail and three dots (two sent comments in white, the
third one in red: the comment that is not posted) into a pixel buffer and writes it as a PNG through zlib
(IHDR + IDAT + IEND chunks).
Why stdlib: the repo has no dependencies, and the icon must be reproducible by anyone with Python 3.9+.
Usage: python tools/make_icon.py [out.png]   (default: assets/icon.png next to this repo)
Does NOT: anti-alias, read fonts, or need Pillow.
"""
import os
import struct
import sys
import zlib

W = H = 512
BG = (0, 0, 0, 0)
BUBBLE = (36, 52, 92, 255)
SENT = (255, 255, 255, 255)
HELD = (226, 61, 74, 255)


def inside_round_rect(x, y, x0, y0, x1, y1, r):
    """True if pixel (x, y) is inside the rectangle [x0, x1) x [y0, y1) with corner radius r."""
    if not (x0 <= x < x1 and y0 <= y < y1):
        return False
    cx = min(max(x, x0 + r), x1 - 1 - r)
    cy = min(max(y, y0 + r), y1 - 1 - r)
    return (x - cx) ** 2 + (y - cy) ** 2 <= r * r


def inside_circle(x, y, cx, cy, r):
    """True if pixel (x, y) is inside the circle with centre (cx, cy) and radius r."""
    return (x - cx) ** 2 + (y - cy) ** 2 <= r * r


def pixel(x, y):
    """Colour of one pixel of the glyph (layers from top to bottom)."""
    for index, cx in enumerate((156, 256, 356)):  # three comments in a row; the third is held back
        if inside_circle(x, y, cx, 232, 38):
            return HELD if index == 2 else SENT
    if inside_round_rect(x, y, 48, 72, 464, 392, 64):
        return BUBBLE
    # tail: a right triangle under the bubble, pointing down-left
    if 392 <= y < 472 and 120 <= x < 120 + (472 - y):
        return BUBBLE
    return BG


def png(width, height, rows):
    """Encode RGBA rows (lists of 4-tuples) as PNG bytes."""
    raw = b"".join(b"\x00" + bytes(c for px in r for c in px) for r in rows)  # filter type 0 per row

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)  # 8-bit RGBA
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b"")


def main():
    """Write the icon to the path given as the first argument, or to assets/icon.png in this repo."""
    out = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))), "assets", "icon.png")
    with open(out, "wb") as f:
        f.write(png(W, H, [[pixel(x, y) for x in range(W)] for y in range(H)]))
    print(out)


if __name__ == "__main__":
    main()

"""Generate launcher.ico (multi-size, 16 to 256 px) - pure Python, no Pillow.

The picture (Launchpad, an original design): a dark rounded tile with a bold
swept-back dart streaking up and to the right, three tapering speed trails
behind it. Every size is drawn from scratch (not shrunk from the big one) so the
small ones stay crisp.

    python make_icon.py            # writes launcher.ico next to this file
"""
from __future__ import annotations

import math
import struct
import sys
from pathlib import Path

from applauncher import gfx

SIZES = (16, 24, 32, 48, 64, 128, 256)
TILE_TOP = (38, 44, 70)
TILE_BOTTOM = (12, 14, 26)
DART_NOSE = (255, 214, 64)
DART_TAIL = (255, 96, 48)
TRAIL = (96, 214, 255)
_R2 = math.sqrt(0.5)
SCALE = 1.22
TIP, HALF, NOTCH = 0.30, 0.21, 0.10          # dart, in units along / across the flight line
TRAILS = ((0.0, 0.035, -0.34, 0.048),        # (offset across, start, end, half-width) of each streak
          (0.135, -0.02, -0.24, 0.036),
          (-0.135, -0.02, -0.24, 0.036))
TRAILS_SMALL = ((0.0, 0.035, -0.36, 0.07),)  # 16-24 px: one bold streak reads better than three blurry ones
SHIFT = 0.025                                # moves the group so it sits centred on the tile


def _over(base: tuple, color: tuple, alpha: float) -> tuple:
    return tuple(base[i] * (1 - alpha) + color[i] * alpha for i in range(3))


def _artwork(x: float, y: float, color: tuple, trails=TRAILS) -> tuple:
    """Paint the dart and its trails over the tile colour at point (x, y) (0..1, y down)."""
    dx, dy = x - 0.5, y - 0.5
    u = (dx - dy) * _R2 / SCALE + SHIFT      # along the flight line (up and to the right)
    v = (dx + dy) * _R2 / SCALE              # across it
    for off, start, end, hw in trails:
        if end <= u <= start:
            t = (u - end) / (start - end)    # 0 at the tail, 1 at the front
            if abs(v - off) <= hw * (0.25 + 0.75 * t):
                color = _over(color, TRAIL, 0.25 + 0.75 * t)
    av = abs(v)
    if u <= TIP and av <= (TIP - u) * HALF / TIP and u >= NOTCH - av * NOTCH / HALF:
        t = min(max((u + 0.02) / (TIP + 0.02), 0.0), 1.0)
        color = _over(DART_TAIL, DART_NOSE, t)
    return color


def _sdf_round_rect(x: float, y: float, cx: float, cy: float, hx: float, hy: float, r: float) -> float:
    qx, qy = abs(x - cx) - (hx - r), abs(y - cy) - (hy - r)
    return math.hypot(max(qx, 0.0), max(qy, 0.0)) + min(max(qx, qy), 0.0) - r


def render(size: int) -> bytes:
    """RGBA bytes (straight alpha) for one square icon frame."""
    ss = 6 if size <= 32 else 4 if size <= 64 else 3
    margin, radius = 0.03, 0.22
    out = bytearray(size * size * 4)
    inv = 1.0 / (size * ss)
    for py in range(size):
        for px in range(size):
            acc_r = acc_g = acc_b = acc_a = 0.0
            for sy in range(ss):
                y = (py * ss + sy + 0.5) * inv
                for sx in range(ss):
                    x = (px * ss + sx + 0.5) * inv
                    d = _sdf_round_rect(x, y, 0.5, 0.5, 0.5 - margin, 0.5 - margin, radius)
                    if d > 0:
                        continue
                    t = (x + y) / 2  # diagonal gradient
                    color = _artwork(x, y, _over(TILE_TOP, TILE_BOTTOM, t), TRAILS_SMALL if size <= 24 else TRAILS)
                    acc_r += color[0]
                    acc_g += color[1]
                    acc_b += color[2]
                    acc_a += 1.0
            o = (py * size + px) * 4
            if acc_a:
                out[o] = int(acc_r / acc_a + 0.5)
                out[o + 1] = int(acc_g / acc_a + 0.5)
                out[o + 2] = int(acc_b / acc_a + 0.5)
                out[o + 3] = int(255 * acc_a / (ss * ss) + 0.5)
    return bytes(out)


def _dib(size: int, rgba: bytes) -> bytes:
    """ICO-style bitmap: BITMAPINFOHEADER (height doubled), bottom-up BGRA, then a 1-bit AND mask."""
    header = struct.pack("<IiiHHIIiiII", 40, size, size * 2, 1, 32, 0, 0, 0, 0, 0, 0)
    rows = bytearray()
    for y in range(size - 1, -1, -1):
        for x in range(size):
            r, g, b, a = rgba[(y * size + x) * 4:(y * size + x) * 4 + 4]
            rows += bytes((b, g, r, a))
    mask_row = ((size + 31) // 32) * 4
    return header + bytes(rows) + bytes(mask_row * size)


def build_ico(sizes=SIZES) -> bytes:
    frames = []
    for size in sizes:
        rgba = render(size)
        data = gfx.png_encode(size, size, rgba, channels=4) if size >= 256 else _dib(size, rgba)
        frames.append((size, data))
    header = struct.pack("<HHH", 0, 1, len(frames))
    offset = 6 + 16 * len(frames)
    entries = bytearray()
    for size, data in frames:
        entries += struct.pack("<BBBBHHII", size % 256, size % 256, 0, 0, 1, 32, len(data), offset)
        offset += len(data)
    return header + bytes(entries) + b"".join(data for _, data in frames)


if __name__ == "__main__":
    target = Path(__file__).with_name("launcher.ico")
    target.write_bytes(build_ico())
    print(f"wrote {target} ({target.stat().st_size} bytes, sizes {', '.join(map(str, SIZES))})")
    sys.exit(0)

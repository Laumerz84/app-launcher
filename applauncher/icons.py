"""Pure-Python procedural SDF vector icon pack and multi-size .ico generator.

Produces crisp anti-aliased RGBA glyphs, squircle icon tiles, PNG bytes, and
multi-resolution Windows .ico files using only the Python standard library and
:mod:`applauncher.gfx`.
"""
from __future__ import annotations

import argparse
import colorsys
import math
import re
import struct
import sys
import zlib
from pathlib import Path
from typing import Callable, Optional

from . import gfx

Color = tuple[int, int, int]
Palette = tuple[Color, Color, Color, Color]

MOTIFS: tuple[str, ...] = (
    "tank",
    "swords",
    "radar",
    "spreadsheet",
    "terminal",
    "cloud",
    "mic",
    "waveform",
    "camera",
    "orbit",
    "home",
    "dna",
    "doc",
    "sync",
    "sparkles",
    "database",
    "monogram",
)

ALIASES: dict[str, str] = {
    "sword": "swords",
    "grid": "spreadsheet",
    "sheet": "spreadsheet",
    "wave": "waveform",
    "audio": "waveform",
    "rocket": "orbit",
    "space": "orbit",
    "house": "home",
    "zoo": "dna",
    "nodes": "dna",
    "page": "doc",
    "refresh": "sync",
    "star": "sparkles",
    "db": "database",
}

_MOTIF_SET = frozenset(MOTIFS)

# High-contrast dark-studio palettes: (tile_top, tile_bottom, primary_fg, accent_fg)
_PALETTES: dict[str, Palette] = {
    "tank": ((38, 44, 38), (18, 22, 19), (218, 226, 210), (245, 166, 35)),
    "swords": ((48, 26, 30), (20, 12, 15), (236, 240, 244), (245, 108, 78)),
    "radar": ((16, 40, 32), (8, 20, 16), (110, 238, 178), (255, 212, 72)),
    "spreadsheet": ((18, 44, 34), (9, 22, 18), (232, 246, 238), (56, 214, 138)),
    "terminal": ((26, 30, 36), (12, 14, 18), (226, 234, 242), (88, 214, 141)),
    "cloud": ((20, 38, 56), (10, 19, 30), (232, 244, 255), (38, 164, 236)),
    "mic": ((46, 26, 34), (22, 12, 17), (246, 236, 238), (242, 96, 72)),
    "waveform": ((16, 38, 46), (8, 18, 24), (156, 236, 248), (255, 184, 64)),
    "camera": ((36, 38, 44), (16, 18, 22), (238, 240, 244), (255, 104, 84)),
    "orbit": ((18, 28, 48), (8, 13, 25), (218, 232, 250), (255, 196, 68)),
    "home": ((44, 36, 28), (20, 16, 13), (245, 236, 222), (236, 136, 38)),
    "dna": ((14, 42, 44), (7, 20, 22), (168, 245, 228), (112, 236, 144)),
    "doc": ((30, 36, 48), (14, 18, 26), (236, 240, 246), (78, 180, 252)),
    "sync": ((18, 44, 40), (8, 22, 20), (220, 246, 240), (72, 224, 176)),
    "sparkles": ((42, 34, 22), (20, 16, 10), (255, 232, 164), (255, 184, 52)),
    "database": ((24, 34, 48), (11, 16, 25), (214, 232, 248), (52, 168, 234)),
}

# Ordered keyword rules for auto_motif: (motif, exact_tokens, long_substrings)
_AUTO_RULES: tuple[tuple[str, tuple[str, ...], tuple[str, ...]], ...] = (
    ("tank", ("tank", "tanks", "panzer", "armor"), ("tank", "panzer", "armor")),
    ("swords", ("sword", "swords", "arena", "camp", "fight", "gladiator", "duel"), ("sword", "arena", "fight", "gladiator")),
    ("radar", ("radar", "league", "scan", "scanner", "telemetry"), ("radar", "league", "scan")),
    ("spreadsheet", ("spreadsheet", "sheet", "sheets", "csv", "grid", "excel", "table"), ("spreadsheet", "sheet", "grid", "excel")),
    ("database", ("database", "duckdb", "sqlite", "postgres", "sql", "db"), ("database", "duckdb", "sqlite", "postgres")),
    ("terminal", ("terminal", "shell", "console", "cmd", "powershell", "codebase", "cli", "bash"), ("terminal", "powershell", "console", "codebase", "shell")),
    ("cloud", ("cloud", "aws", "server", "cpu", "cluster"), ("cloud", "server")),
    ("mic", ("mic", "voice", "tuner", "relay", "speech"), ("microphone", "voice", "tuner", "relay")),
    ("waveform", ("waveform", "wave", "sound", "audio", "music", "jam", "synth"), ("waveform", "wave", "sound", "audio", "music", "synth")),
    ("camera", ("camera", "shot", "clip", "screen", "photo", "video", "cam"), ("camera", "screen", "photo", "video")),
    ("orbit", ("orbit", "rocket", "planet", "starship", "space"), ("orbit", "rocket", "planet", "starship")),
    ("dna", ("dna", "zoo", "evolve", "lab", "gene", "genome"), ("evolve", "gene", "genome")),
    ("doc", ("doc", "docs", "read", "reader", "note", "notes", "page", "html", "http", "museum"), ("document", "reader", "note", "page", "html", "http", "museum")),
    ("sync", ("sync", "update", "updater", "git", "refresh"), ("update", "sync", "refresh")),
    ("sparkles", ("sparkles", "spark", "bench", "benchmark", "ray", "light"), ("spark", "bench", "raytrace", "light")),
    ("home", ("home", "hub", "base"), ("home", "base")),
)

_GLYPH_CACHE: dict[tuple[str, int, str], bytes] = {}
_MAX_CACHE_ENTRIES = 512


def parse_glyph_spec(spec: str) -> Optional[str]:
    """Parse a ``glyph:<name>`` icon specification into a canonical motif name."""
    if not isinstance(spec, str):
        return None
    cleaned = spec.strip()
    if not cleaned.lower().startswith("glyph:"):
        return None
    raw_name = cleaned[6:].strip().lower()
    canonical = ALIASES.get(raw_name, raw_name)
    return canonical if canonical in _MOTIF_SET else "monogram"


def auto_motif(name: str, command: str = "", args: object = ()) -> str:
    """Deterministically choose a canonical motif from generic app metadata."""
    haystack = f"{name} {command} {args}".lower()
    tokens = set(re.findall(r"[a-z0-9]+", haystack))
    for motif, exact_tokens, _ in _AUTO_RULES:
        if any(tok in tokens for tok in exact_tokens):
            return motif
    for motif, _, substrings in _AUTO_RULES:
        if any(sub in haystack for sub in substrings):
            return motif
    return "monogram"


def _hls_rgb(h: float, l: float, s: float) -> Color:
    r, g, b = colorsys.hls_to_rgb(h % 1.0, l, s)
    return int(r * 255 + 0.5), int(g * 255 + 0.5), int(b * 255 + 0.5)


def motif_palette(motif: str, label: str = "") -> Palette:
    """Return ``(tile_top, tile_bottom, primary_fg, accent_fg)`` for *motif*."""
    canonical = ALIASES.get(motif, motif)
    if canonical in _PALETTES:
        return _PALETTES[canonical]
    hue = (zlib.crc32(label.strip().lower().encode("utf-8")) % 360) / 360.0
    tile_top = _hls_rgb(hue, 0.22, 0.45)
    tile_bottom = _hls_rgb(hue, 0.11, 0.45)
    primary = (242, 244, 248)
    accent = _hls_rgb(hue + 0.08, 0.66, 0.80)
    return tile_top, tile_bottom, primary, accent


# --------------------------------------------------------------------------- 2D SDF primitives
def sdf_circle(x: float, y: float, cx: float, cy: float, r: float) -> float:
    """Signed distance to a circle centered at ``(cx, cy)`` with radius *r*."""
    return math.hypot(x - cx, y - cy) - r


def sdf_box(x: float, y: float, cx: float, cy: float, hx: float, hy: float) -> float:
    """Signed distance to an axis-aligned box with half-extents ``(hx, hy)``."""
    dx = abs(x - cx) - hx
    dy = abs(y - cy) - hy
    return math.hypot(max(dx, 0.0), max(dy, 0.0)) + min(max(dx, dy), 0.0)


def sdf_round_box(x: float, y: float, cx: float, cy: float, hx: float, hy: float, r: float) -> float:
    """Signed distance to a rounded box centered at ``(cx, cy)``."""
    r = min(r, hx, hy)
    dx = abs(x - cx) - (hx - r)
    dy = abs(y - cy) - (hy - r)
    return math.hypot(max(dx, 0.0), max(dy, 0.0)) + min(max(dx, dy), 0.0) - r


def sdf_segment(x: float, y: float, ax: float, ay: float, bx: float, by: float, r: float = 0.0) -> float:
    """Signed distance to a capsule segment from ``(ax, ay)`` to ``(bx, by)``."""
    pax, pay = x - ax, y - ay
    bax, bay = bx - ax, by - ay
    denom = bax * bax + bay * bay
    if denom <= 1e-12:
        return math.hypot(pax, pay) - r
    t = (pax * bax + pay * bay) / denom
    h = 0.0 if t < 0.0 else 1.0 if t > 1.0 else t
    return math.hypot(pax - bax * h, pay - bay * h) - r


def sdf_ring(x: float, y: float, cx: float, cy: float, r: float, half_thickness: float) -> float:
    """Signed distance to a circular ring centered at ``(cx, cy)``."""
    return abs(math.hypot(x - cx, y - cy) - r) - half_thickness


def sdf_triangle(
    x: float, y: float, ax: float, ay: float, bx: float, by: float, cx: float, cy: float
) -> float:
    """Signed distance to triangle ``(A, B, C)``."""
    e0x, e0y = bx - ax, by - ay
    e1x, e1y = cx - bx, cy - by
    e2x, e2y = ax - cx, ay - cy
    v0x, v0y = x - ax, y - ay
    v1x, v1y = x - bx, y - by
    v2x, v2y = x - cx, y - cy

    t0 = (v0x * e0x + v0y * e0y) / (e0x * e0x + e0y * e0y)
    t0 = 0.0 if t0 < 0.0 else 1.0 if t0 > 1.0 else t0
    t1 = (v1x * e1x + v1y * e1y) / (e1x * e1x + e1y * e1y)
    t1 = 0.0 if t1 < 0.0 else 1.0 if t1 > 1.0 else t1
    t2 = (v2x * e2x + v2y * e2y) / (e2x * e2x + e2y * e2y)
    t2 = 0.0 if t2 < 0.0 else 1.0 if t2 > 1.0 else t2

    pq0x, pq0y = v0x - e0x * t0, v0y - e0y * t0
    pq1x, pq1y = v1x - e1x * t1, v1y - e1y * t1
    pq2x, pq2y = v2x - e2x * t2, v2y - e2y * t2

    s = 1.0 if (e0x * e2y - e0y * e2x) >= 0.0 else -1.0
    d_sq = min(
        pq0x * pq0x + pq0y * pq0y,
        pq1x * pq1x + pq1y * pq1y,
        pq2x * pq2x + pq2y * pq2y,
    )
    c_min = min(
        s * (v0x * e0y - v0y * e0x),
        s * (v1x * e1y - v1y * e1x),
        s * (v2x * e2y - v2y * e2x),
    )
    return -math.sqrt(d_sq) if c_min > 0.0 else math.sqrt(d_sq)


def sdf_polygon(x: float, y: float, pts: tuple[tuple[float, float], ...]) -> float:
    """Signed distance to a simple closed polygon defined by *pts*."""
    v0x, v0y = pts[0]
    d = (x - v0x) * (x - v0x) + (y - v0y) * (y - v0y)
    s = 1.0
    n = len(pts)
    for i in range(n):
        ax, ay = pts[i]
        bx, by = pts[i - 1]
        ex, ey = bx - ax, by - ay
        wx, wy = x - ax, y - ay
        denom = ex * ex + ey * ey
        t = 0.0 if denom <= 1e-12 else (wx * ex + wy * ey) / denom
        if t < 0.0:
            t = 0.0
        elif t > 1.0:
            t = 1.0
        pqx, pqy = wx - ex * t, wy - ey * t
        dist_sq = pqx * pqx + pqy * pqy
        if dist_sq < d:
            d = dist_sq
        c0 = y >= ay
        c1 = y < by
        c2 = ex * wy > ey * wx
        if (c0 and c1 and c2) or (not c0 and not c1 and not c2):
            s = -s
    return s * math.sqrt(d)


def sdf_arc(
    x: float,
    y: float,
    cx: float,
    cy: float,
    r: float,
    half_thickness: float,
    mid_angle: float,
    half_aperture: float,
) -> float:
    """Signed distance to a circular arc with rounded endcaps."""
    dx, dy = x - cx, y - cy
    ca, sa = math.cos(mid_angle), math.sin(mid_angle)
    px = dx * ca + dy * sa
    py = abs(-dx * sa + dy * ca)
    sc_x, sc_y = math.cos(half_aperture), math.sin(half_aperture)
    if sc_y * px > sc_x * py:
        return abs(math.hypot(px, py) - r) - half_thickness
    return math.hypot(px - r * sc_x, py - r * sc_y) - half_thickness


# --------------------------------------------------------------------------- motif artwork
# Evaluators return (d_primary, d_accent, d_soft_accent).
# Negative distance means inside the shape. Accent renders over primary;
# soft_accent renders as a 35%-opacity accent wash behind primary/accent.
_FAR = 10.0

_RADAR_COS0, _RADAR_SIN0 = math.cos(-0.375 * math.pi), math.sin(-0.375 * math.pi)
_RADAR_SCX, _RADAR_SCY = math.cos(0.125 * math.pi), math.sin(0.125 * math.pi)

_ORBIT_COS, _ORBIT_SIN = math.cos(-0.49), math.sin(-0.49)

_SYNC_MID1 = -0.54 * math.pi
_SYNC_MID2 = 0.46 * math.pi
_SYNC_AP = 0.375 * math.pi


def _hseg(x: float, y: float, ax: float, bx: float, cy: float, r: float) -> float:
    """Fast SDF for a horizontal capsule segment (ax <= bx)."""
    dx = ax - x if x < ax else (x - bx if x > bx else 0.0)
    dy = y - cy
    return math.hypot(dx, dy) - r


def _vseg(x: float, y: float, cx: float, ay: float, by: float, r: float) -> float:
    """Fast SDF for a vertical capsule segment (ay <= by)."""
    dx = x - cx
    dy = ay - y if y < ay else (y - by if y > by else 0.0)
    return math.hypot(dx, dy) - r


def _star4_sdf(x: float, y: float, cx: float, cy: float, outer: float, inner: float) -> float:
    """Exact 1-Lipschitz SDF for an 8-fold symmetric 4-point concave star."""
    px = abs(x - cx)
    py = abs(y - cy)
    if py > px:
        px, py = py, px
    bx = by = inner * 0.70710678
    ex, ey = bx - outer, by
    wx, wy = px - outer, py
    t = (wx * ex + wy * ey) / (ex * ex + ey * ey)
    if t < 0.0:
        t = 0.0
    elif t > 1.0:
        t = 1.0
    d = math.hypot(wx - ex * t, wy - ey * t)
    return -d if (wx * ey - wy * ex) < 0.0 else d


def _eval_tank(x: float, y: float) -> tuple[float, float, float]:
    tread = _hseg(x, y, 0.262, 0.698, 0.70, 0.092)
    # Sloped hull (0.18,0.61)-(0.28,0.48)-(0.68,0.48)-(0.79,0.61)
    hb = sdf_box(x, y, 0.485, 0.545, 0.305, 0.065)
    hs_l = (0.28 - x) * 0.7926 + (0.48 - y) * 0.6097
    hs_r = (x - 0.68) * 0.7634 + (0.48 - y) * 0.6459
    hull = max(hb, hs_l, hs_r)
    # Turret dome (0.30,0.48)-(0.35,0.34)-(0.58,0.34)-(0.63,0.48)
    tb = sdf_box(x, y, 0.465, 0.410, 0.165, 0.070)
    ts_l = (0.35 - x) * 0.9417 + (0.34 - y) * 0.3363
    ts_r = (x - 0.58) * 0.9417 + (0.34 - y) * 0.3363
    turret = max(tb, ts_l, ts_r)
    d_prim = min(tread, hull, turret)

    barrel = sdf_segment(x, y, 0.57, 0.40, 0.85, 0.27, 0.030)
    muzzle = sdf_segment(x, y, 0.81, 0.288, 0.86, 0.265, 0.044)
    w1 = math.hypot(x - 0.28, y - 0.70) - 0.034
    w2 = math.hypot(x - 0.48, y - 0.70) - 0.034
    w3 = math.hypot(x - 0.68, y - 0.70) - 0.034
    return d_prim, min(barrel, muzzle, w1, w2, w3), _FAR


def _eval_swords(x: float, y: float) -> tuple[float, float, float]:
    # Diamond shield backing (exact Euclidean distance to 4 symmetric edges)
    d_soft = abs(x - 0.50) * 0.7573 + abs(y - 0.50) * 0.6521 - 0.2348
    # Rotate into both diagonal sword frames (u along blade, v across)
    dx, dy = x - 0.50, y - 0.50
    u1 = (dx - dy) * 0.70710678
    v1 = abs(dx + dy) * 0.70710678
    u2 = (-dx - dy) * 0.70710678
    v2 = abs(-dx + dy) * 0.70710678
    b1 = max(sdf_box(u1, v1, 0.08, 0.0, 0.33, 0.032), (u1 - 0.34) * 0.7071 + v1 * 0.7071 - 0.049)
    b2 = max(sdf_box(u2, v2, 0.08, 0.0, 0.33, 0.032), (u2 - 0.34) * 0.7071 + v2 * 0.7071 - 0.049)
    d_prim = min(b1, b2)

    g1 = sdf_box(u1, v1, -0.25, 0.0, 0.025, 0.130)
    g2 = sdf_box(u2, v2, -0.25, 0.0, 0.025, 0.130)
    h1 = _hseg(u1, v1, -0.42, -0.26, 0.0, 0.022)
    h2 = _hseg(u2, v2, -0.42, -0.26, 0.0, 0.022)
    p1 = math.hypot(u1 + 0.44, v1) - 0.038
    p2 = math.hypot(u2 + 0.44, v2) - 0.038
    return d_prim, min(g1, g2, h1, h2, p1, p2), d_soft


def _eval_radar(x: float, y: float) -> tuple[float, float, float]:
    dx, dy = x - 0.50, y - 0.50
    r = math.hypot(dx, dy)
    r_outer = abs(r - 0.34) - 0.024
    r_inner = abs(r - 0.19) - 0.018
    pivot = r - 0.042
    # Crosshair ticks (symmetric across x=0.5 and y=0.5)
    adx, ady = abs(dx), abs(dy)
    t_h = _hseg(adx, ady, 0.26, 0.39, 0.0, 0.018)
    t_v = _vseg(adx, ady, 0.0, 0.26, 0.39, 0.018)
    d_prim = min(r_outer, r_inner, pivot, t_h, t_v)

    sweep_line = sdf_segment(x, y, 0.50, 0.50, 0.726, 0.274, 0.018)
    blip = math.hypot(x - 0.62, y - 0.31) - 0.050
    d_acc = min(sweep_line, blip)

    px = dx * _RADAR_COS0 + dy * _RADAR_SIN0
    py = abs(-dx * _RADAR_SIN0 + dy * _RADAR_COS0)
    d_soft = max(r - 0.32, py * _RADAR_SCX - px * _RADAR_SCY)
    return d_prim, d_acc, d_soft


def _eval_spreadsheet(x: float, y: float) -> tuple[float, float, float]:
    frame = abs(sdf_round_box(x, y, 0.5, 0.5, 0.34, 0.31, 0.07)) - 0.025
    v1 = _vseg(x, y, 0.39, 0.35, 0.79, 0.018)
    v2 = _vseg(x, y, 0.61, 0.35, 0.79, 0.018)
    h1 = _hseg(x, y, 0.19, 0.81, 0.57, 0.018)
    d_prim = min(frame, v1, v2, h1)
    header_inner = sdf_round_box(x, y, 0.5, 0.5, 0.31, 0.28, 0.05)
    return d_prim, max(header_inner, y - 0.34), _FAR


def _eval_terminal(x: float, y: float) -> tuple[float, float, float]:
    frame = abs(sdf_round_box(x, y, 0.5, 0.51, 0.35, 0.30, 0.07)) - 0.025
    bar = _hseg(x, y, 0.17, 0.83, 0.35, 0.016)
    # Symmetric chevron around y = 0.57
    cy_m = 0.57 - abs(y - 0.57)
    chev = sdf_segment(x, cy_m, 0.27, 0.47, 0.42, 0.57, 0.030)
    d_prim = min(frame, bar, chev)
    dot1 = math.hypot(x - 0.24, y - 0.285) - 0.022
    dot2 = math.hypot(x - 0.31, y - 0.285) - 0.022
    dot3 = math.hypot(x - 0.38, y - 0.285) - 0.022
    cursor = _hseg(x, y, 0.49, 0.69, 0.67, 0.030)
    return d_prim, min(dot1, dot2, dot3, cursor), _FAR


def _eval_cloud(x: float, y: float) -> tuple[float, float, float]:
    base = _hseg(x, y, 0.33, 0.67, 0.58, 0.12)
    lobe_l = math.hypot(x - 0.31, y - 0.53) - 0.145
    lobe_c = math.hypot(x - 0.49, y - 0.40) - 0.175
    lobe_r = math.hypot(x - 0.68, y - 0.51) - 0.140
    d_prim = min(base, lobe_l, lobe_c, lobe_r)
    link = _hseg(x, y, 0.34, 0.66, 0.56, 0.016)
    n1 = math.hypot(x - 0.34, y - 0.56) - 0.044
    n2 = math.hypot(x - 0.50, y - 0.56) - 0.044
    n3 = math.hypot(x - 0.66, y - 0.56) - 0.044
    return d_prim, min(link, n1, n2, n3), _FAR


def _eval_mic(x: float, y: float) -> tuple[float, float, float]:
    pill = sdf_round_box(x, y, 0.50, 0.34, 0.11, 0.18, 0.11)
    stem = _vseg(x, y, 0.50, 0.63, 0.80, 0.025)
    base = _hseg(x, y, 0.34, 0.66, 0.81, 0.028)
    d_prim = min(pill, stem, base)
    cradle = sdf_arc(x, y, 0.50, 0.42, 0.21, 0.025, 0.5 * math.pi, 0.5 * math.pi)
    arm_sym = _vseg(0.50 + abs(x - 0.50), y, 0.71, 0.35, 0.42, 0.025)
    g1 = _hseg(x, y, 0.44, 0.56, 0.29, 0.015)
    g2 = _hseg(x, y, 0.44, 0.56, 0.36, 0.015)
    return d_prim, min(cradle, arm_sym, g1, g2), _FAR


def _eval_waveform(x: float, y: float) -> tuple[float, float, float]:
    ax = 0.50 + abs(x - 0.50)
    b_outer = _vseg(ax, y, 0.78, 0.414, 0.586, 0.044)
    b_center = _vseg(x, y, 0.50, 0.214, 0.786, 0.044)
    d_prim = min(b_outer, b_center)
    b_inner = _vseg(ax, y, 0.64, 0.314, 0.686, 0.044)
    cap = max(b_center, y - 0.37)
    return d_prim, min(b_inner, cap), _FAR


def _eval_camera(x: float, y: float) -> tuple[float, float, float]:
    body = abs(sdf_round_box(x, y, 0.50, 0.54, 0.34, 0.25, 0.07)) - 0.026
    prism = sdf_round_box(x, y, 0.50, 0.24, 0.12, 0.04, 0.02)
    r_lens = math.hypot(x - 0.50, y - 0.54)
    lens_ring = abs(r_lens - 0.145) - 0.025
    d_prim = min(body, prism, lens_ring)
    lens_core = r_lens - 0.062
    flash = math.hypot(x - 0.73, y - 0.38) - 0.032
    return d_prim, min(lens_core, flash), _FAR


def _eval_orbit(x: float, y: float) -> tuple[float, float, float]:
    dx, dy = x - 0.50, y - 0.50
    planet = math.hypot(dx, dy) - 0.18
    rx = dx * _ORBIT_COS + dy * _ORBIT_SIN
    ry = -dx * _ORBIT_SIN + dy * _ORBIT_COS
    a, b = 0.37, 0.125
    gx = rx / (a * a)
    gy = ry / (b * b)
    grad = math.hypot(gx, gy)
    d_ell = 1.0 if grad < 1e-9 else abs((rx * gx + ry * gy) - 1.0) / (2.0 * grad) - 0.024
    if ry < 0.0 and planet < 0.0:
        d_ell = max(d_ell, -planet)
    sat = math.hypot(x - 0.77, y - 0.31) - 0.056
    return planet, min(d_ell, sat), _FAR


def _eval_home(x: float, y: float) -> tuple[float, float, float]:
    ax = 0.50 + abs(x - 0.50)
    roof = sdf_segment(ax, y, 0.50, 0.20, 0.83, 0.49, 0.032)
    walls = max(sdf_box(x, y, 0.50, 0.52, 0.24, 0.26), abs(x - 0.50) * 0.6585 + (0.26 - y) * 0.7526)
    d_prim = min(roof, walls)
    d_acc = sdf_round_box(x, y, 0.50, 0.65, 0.085, 0.13, 0.03)
    return d_prim, d_acc, _FAR


def _eval_dna(x: float, y: float) -> tuple[float, float, float]:
    # Double-helix symmetric across y = 0.50
    ay = 0.50 - abs(y - 0.50)
    s_a = sdf_segment(x, ay, 0.30, 0.25, 0.62, 0.50, 0.022)
    s_b = sdf_segment(x, ay, 0.70, 0.25, 0.38, 0.50, 0.022)
    r_outer = _hseg(x, ay, 0.30, 0.70, 0.25, 0.019)
    r_mid = _hseg(x, y, 0.38, 0.62, 0.50, 0.019)
    d_prim = min(s_a, s_b, r_outer, r_mid)
    n_outer = math.hypot(abs(x - 0.50) - 0.20, ay - 0.25) - 0.048
    n_mid = math.hypot(abs(x - 0.50) - 0.12, y - 0.50) - 0.048
    return d_prim, min(n_outer, n_mid), _FAR


def _eval_doc(x: float, y: float) -> tuple[float, float, float]:
    bevel = (x - y - 0.44) * 0.70710678
    page = max(sdf_box(x, y, 0.50, 0.50, 0.28, 0.34), bevel)
    cut2 = _hseg(x, y, 0.32, 0.66, 0.58, 0.026)
    cut3 = _hseg(x, y, 0.32, 0.55, 0.71, 0.026)
    d_prim = max(page, -min(cut2, cut3))
    fold = max(0.60 - x, y - 0.34, bevel)
    bar1 = _hseg(x, y, 0.32, 0.66, 0.45, 0.028)
    return d_prim, min(fold, bar1), _FAR


def _eval_sync(x: float, y: float) -> tuple[float, float, float]:
    arc1 = sdf_arc(x, y, 0.50, 0.50, 0.28, 0.036, _SYNC_MID1, _SYNC_AP)
    arr1 = sdf_triangle(x, y, 0.79, 0.44, 0.64, 0.38, 0.81, 0.28)
    d_prim = min(arc1, arr1)
    arc2 = sdf_arc(x, y, 0.50, 0.50, 0.28, 0.036, _SYNC_MID2, _SYNC_AP)
    arr2 = sdf_triangle(x, y, 0.21, 0.56, 0.36, 0.62, 0.19, 0.72)
    return d_prim, min(arc2, arr2), _FAR


def _eval_sparkles(x: float, y: float) -> tuple[float, float, float]:
    d_prim = _star4_sdf(x, y, 0.43, 0.55, 0.31, 0.092)
    d_acc = min(_star4_sdf(x, y, 0.73, 0.26, 0.145, 0.044), math.hypot(x - 0.22, y - 0.27) - 0.032)
    return d_prim, d_acc, _FAR


def _eval_database(x: float, y: float) -> tuple[float, float, float]:
    top = _hseg(x, y, 0.295, 0.705, 0.29, 0.085)
    mid = _hseg(x, y, 0.295, 0.705, 0.50, 0.085)
    bot = _hseg(x, y, 0.295, 0.705, 0.71, 0.085)
    d_prim = min(top, mid, bot)
    spec = _hseg(x, y, 0.316, 0.684, 0.26, 0.036)
    led1 = math.hypot(x - 0.30, y - 0.50) - 0.025
    led2 = math.hypot(x - 0.30, y - 0.71) - 0.025
    return d_prim, min(spec, led1, led2), _FAR


# Vector stroke coordinates for A-Z, 0-9, ?
_L, _L2, _M, _R2, _R = 0.33, 0.39, 0.50, 0.61, 0.67
_T, _T1, _M1, _MY, _M2, _B1, _B = 0.25, 0.32, 0.44, 0.50, 0.56, 0.68, 0.75

_MONO_STROKES: dict[str, tuple[tuple[float, float, float, float], ...]] = {
    "A": ((_L, _B, _M, _T), (_M, _T, _R, _B), (0.39, 0.58, 0.61, 0.58)),
    "B": ((_L, _T, _L, _B), (_L, _T, _R2, _T), (_R2, _T, _R, _T1), (_R, _T1, _R, _M1), (_R, _M1, _R2, _MY),
          (_L, _MY, _R2, _MY), (_R2, _MY, _R, _M2), (_R, _M2, _R, _B1), (_R, _B1, _R2, _B), (_R2, _B, _L, _B)),
    "C": ((_R, _T1, _R2, _T), (_R2, _T, _L2, _T), (_L2, _T, _L, _T1), (_L, _T1, _L, _B1),
          (_L, _B1, _L2, _B), (_L2, _B, _R2, _B), (_R2, _B, _R, _B1)),
    "D": ((_L, _T, _L, _B), (_L, _T, _R2, _T), (_R2, _T, _R, _T1), (_R, _T1, _R, _B1), (_R, _B1, _R2, _B), (_R2, _B, _L, _B)),
    "E": ((_R, _T, _L, _T), (_L, _T, _L, _B), (_L, _B, _R, _B), (_L, _MY, _R2, _MY)),
    "F": ((_R, _T, _L, _T), (_L, _T, _L, _B), (_L, _MY, _R2, _MY)),
    "G": ((_R, _T1, _R2, _T), (_R2, _T, _L2, _T), (_L2, _T, _L, _T1), (_L, _T1, _L, _B1),
          (_L, _B1, _L2, _B), (_L2, _B, _R2, _B), (_R2, _B, _R, _B1), (_R, _B1, _R, _MY), (_R, _MY, 0.52, _MY)),
    "H": ((_L, _T, _L, _B), (_R, _T, _R, _B), (_L, _MY, _R, _MY)),
    "I": ((_L2, _T, _R2, _T), (_M, _T, _M, _B), (_L2, _B, _R2, _B)),
    "J": ((_R, _T, _R, _B1), (_R, _B1, _R2, _B), (_R2, _B, _L2, _B), (_L2, _B, _L, _B1)),
    "K": ((_L, _T, _L, _B), (_R, _T, _L, 0.54), (0.44, 0.47, _R, _B)),
    "L": ((_L, _T, _L, _B), (_L, _B, _R, _B)),
    "M": ((_L, _B, _L, _T), (_L, _T, _M, 0.55), (_M, 0.55, _R, _T), (_R, _T, _R, _B)),
    "N": ((_L, _B, _L, _T), (_L, _T, _R, _B), (_R, _B, _R, _T)),
    "O": ((_L2, _T, _R2, _T), (_R2, _T, _R, _T1), (_R, _T1, _R, _B1), (_R, _B1, _R2, _B),
          (_R2, _B, _L2, _B), (_L2, _B, _L, _B1), (_L, _B1, _L, _T1), (_L, _T1, _L2, _T)),
    "P": ((_L, _B, _L, _T), (_L, _T, _R2, _T), (_R2, _T, _R, _T1), (_R, _T1, _R, _M1), (_R, _M1, _R2, _MY), (_R2, _MY, _L, _MY)),
    "Q": ((_L2, _T, _R2, _T), (_R2, _T, _R, _T1), (_R, _T1, _R, _B1), (_R, _B1, _R2, _B),
          (_R2, _B, _L2, _B), (_L2, _B, _L, _B1), (_L, _B1, _L, _T1), (_L, _T1, _L2, _T), (0.54, 0.62, 0.70, 0.78)),
    "R": ((_L, _B, _L, _T), (_L, _T, _R2, _T), (_R2, _T, _R, _T1), (_R, _T1, _R, _M1), (_R, _M1, _R2, _MY),
          (_R2, _MY, _L, _MY), (0.52, _MY, _R, _B)),
    "S": ((_R, _T1, _R2, _T), (_R2, _T, _L2, _T), (_L2, _T, _L, _T1), (_L, _T1, _L, _M1), (_L, _M1, _L2, _MY),
          (_L2, _MY, _R2, _MY), (_R2, _MY, _R, _M2), (_R, _M2, _R, _B1), (_R, _B1, _R2, _B), (_R2, _B, _L2, _B), (_L2, _B, _L, _B1)),
    "T": ((_L, _T, _R, _T), (_M, _T, _M, _B)),
    "U": ((_L, _T, _L, _B1), (_L, _B1, _L2, _B), (_L2, _B, _R2, _B), (_R2, _B, _R, _B1), (_R, _B1, _R, _T)),
    "V": ((_L, _T, _M, _B), (_M, _B, _R, _T)),
    "W": ((_L, _T, 0.40, _B), (0.40, _B, _M, 0.45), (_M, 0.45, 0.60, _B), (0.60, _B, _R, _T)),
    "X": ((_L, _T, _R, _B), (_R, _T, _L, _B)),
    "Y": ((_L, _T, _M, 0.52), (_R, _T, _M, 0.52), (_M, 0.52, _M, _B)),
    "Z": ((_L, _T, _R, _T), (_R, _T, _L, _B), (_L, _B, _R, _B)),
    "0": ((_L2, _T, _R2, _T), (_R2, _T, _R, _T1), (_R, _T1, _R, _B1), (_R, _B1, _R2, _B),
          (_R2, _B, _L2, _B), (_L2, _B, _L, _B1), (_L, _B1, _L, _T1), (_L, _T1, _L2, _T), (0.41, 0.63, 0.59, 0.37)),
    "1": ((0.40, 0.34, _M, _T), (_M, _T, _M, _B), (0.37, _B, 0.63, _B)),
    "2": ((_L, _T1, _L2, _T), (_L2, _T, _R2, _T), (_R2, _T, _R, _T1), (_R, _T1, _R, 0.43), (_R, 0.43, _L, _B), (_L, _B, _R, _B)),
    "3": ((_L, _T1, _L2, _T), (_L2, _T, _R2, _T), (_R2, _T, _R, _T1), (_R, _T1, _R, _M1), (_R, _M1, _R2, _MY),
          (0.46, _MY, _R2, _MY), (_R2, _MY, _R, _M2), (_R, _M2, _R, _B1), (_R, _B1, _R2, _B), (_R2, _B, _L2, _B), (_L2, _B, _L, _B1)),
    "4": ((0.60, _B, 0.60, _T), (0.60, _T, _L, 0.58), (_L, 0.58, _R, 0.58)),
    "5": ((_R, _T, _L, _T), (_L, _T, _L, 0.46), (_L, 0.46, _R2, 0.46), (_R2, 0.46, _R, 0.55),
          (_R, 0.55, _R, _B1), (_R, _B1, _R2, _B), (_R2, _B, _L2, _B), (_L2, _B, _L, _B1)),
    "6": ((_R, _T1, _R2, _T), (_R2, _T, _L2, _T), (_L2, _T, _L, _T1), (_L, _T1, _L, _B1), (_L, _B1, _L2, _B),
          (_L2, _B, _R2, _B), (_R2, _B, _R, _B1), (_R, _B1, _R, _M2), (_R, _M2, _R2, _MY), (_R2, _MY, _L, _MY)),
    "7": ((_L, _T, _R, _T), (_R, _T, 0.43, _B)),
    "8": ((_L2, _T, _R2, _T), (_R2, _T, _R, _T1), (_R, _T1, _R, _M1), (_R, _M1, _R2, _MY), (_L2, _MY, _R2, _MY),
          (_L2, _MY, _L, _M1), (_L, _M1, _L, _T1), (_L, _T1, _L2, _T), (_L2, _MY, _L, _M2), (_L, _M2, _L, _B1),
          (_L, _B1, _L2, _B), (_L2, _B, _R2, _B), (_R2, _B, _R, _B1), (_R, _B1, _R, _M2), (_R, _M2, _R2, _MY)),
    "9": ((_R, _B1, _R2, _B), (_R2, _B, _L2, _B), (_L2, _B, _L, _B1), (_L, _T1, _L2, _T), (_L2, _T, _R2, _T),
          (_R2, _T, _R, _T1), (_R, _T1, _R, _B1), (_L, _T1, _L, _M1), (_L, _M1, _L2, _MY), (_L2, _MY, _R, _MY)),
    "?": ((_L, _T1, _L2, _T), (_L2, _T, _R2, _T), (_R2, _T, _R, _T1), (_R, _T1, _R, 0.43), (_R, 0.43, _M, 0.52), (_M, 0.52, _M, 0.60)),
}


def _compile_strokes(
    strokes: tuple[tuple[float, float, float, float], ...],
) -> tuple[tuple[float, float, float, float, float], ...]:
    compiled = []
    for ax, ay, bx, by in strokes:
        bax, bay = bx - ax, by - ay
        denom = bax * bax + bay * bay
        compiled.append((ax, ay, bax, bay, 1.0 / denom if denom > 1e-12 else 0.0))
    return tuple(compiled)


_MONO_COMPILED: dict[str, tuple[tuple[float, float, float, float, float], ...]] = {
    ch: _compile_strokes(strokes) for ch, strokes in _MONO_STROKES.items()
}


def _make_monogram_eval(ch: str) -> Callable[[float, float], tuple[float, float, float]]:
    strokes = _MONO_COMPILED.get(ch, _MONO_COMPILED["?"])
    has_dot = ch == "?"
    hypot = math.hypot

    def _eval(x: float, y: float) -> tuple[float, float, float]:
        d_prim = _FAR
        if 0.25 <= x <= 0.75 and 0.17 <= y <= 0.83:
            d_sq = _FAR
            for ax, ay, bax, bay, inv_d in strokes:
                pax, pay = x - ax, y - ay
                t = (pax * bax + pay * bay) * inv_d
                if t <= 0.0:
                    ds = pax * pax + pay * pay
                elif t >= 1.0:
                    dx, dy = pax - bax, pay - bay
                    ds = dx * dx + dy * dy
                else:
                    dx, dy = pax - bax * t, pay - bay * t
                    ds = dx * dx + dy * dy
                if ds < d_sq:
                    d_sq = ds
            d_prim = math.sqrt(d_sq) - 0.044
            if has_dot:
                d_dot = hypot(x - 0.50, y - 0.74) - 0.046
                if d_dot < d_prim:
                    d_prim = d_dot
        # Subtle geometric corner accents (top-right and bottom-left L-brackets)
        d_acc = _FAR
        if x >= 0.68 and y <= 0.32:
            d_acc = min(_hseg(x, y, 0.74, 0.84, 0.16, 0.020), _vseg(x, y, 0.84, 0.16, 0.26, 0.020))
        elif x <= 0.32 and y >= 0.68:
            d_acc = min(_vseg(x, y, 0.16, 0.74, 0.84, 0.020), _hseg(x, y, 0.16, 0.26, 0.84, 0.020))
        return d_prim, d_acc, _FAR

    return _eval


_EVALUATORS: dict[str, Callable[[float, float], tuple[float, float, float]]] = {
    "tank": _eval_tank,
    "swords": _eval_swords,
    "radar": _eval_radar,
    "spreadsheet": _eval_spreadsheet,
    "terminal": _eval_terminal,
    "cloud": _eval_cloud,
    "mic": _eval_mic,
    "waveform": _eval_waveform,
    "camera": _eval_camera,
    "orbit": _eval_orbit,
    "home": _eval_home,
    "dna": _eval_dna,
    "doc": _eval_doc,
    "sync": _eval_sync,
    "sparkles": _eval_sparkles,
    "database": _eval_database,
}


def _resolve_motif_and_eval(motif: str, label: str) -> tuple[str, Callable[[float, float], tuple[float, float, float]], str]:
    canonical = ALIASES.get(motif.strip().lower(), motif.strip().lower())
    if canonical not in _MOTIF_SET:
        canonical = "monogram"
    if canonical == "monogram":
        ch = gfx.badge_letter(label)
        return canonical, _make_monogram_eval(ch), label.strip().lower()
    return canonical, _EVALUATORS[canonical], ""


# --------------------------------------------------------------------------- rendering
def render_glyph_rgba(motif: str, size: int, label: str = "") -> bytes:
    """Render *motif* as ``size * size * 4`` straight-alpha RGBA bytes on transparent bg."""
    if size <= 0:
        raise ValueError("size must be positive")
    canonical, evaluator, norm_label = _resolve_motif_and_eval(motif, label)
    cache_key = (canonical, size, norm_label)
    cached = _GLYPH_CACHE.get(cache_key)
    if cached is not None:
        return cached

    _, _, primary, accent = motif_palette(canonical, label)
    pr, pg, pb = primary
    ar, ag, ab = accent
    fpr, fpg, fpb = float(pr), float(pg), float(pb)
    far, fag, fab = float(ar), float(ag), float(ab)
    sar, sag, sab = ar * 0.35, ag * 0.35, ab * 0.35

    ss = 4 if size < 96 else (3 if size < 192 else 2)
    ss_sq = ss * ss
    inv = 1.0 / size
    sub_step = inv / ss
    sub_offsets = tuple((s + 0.5) * sub_step - 0.5 * inv for s in range(ss))
    # 1-Lipschitz bound: sqrt(0.5)/size ~ 0.7071/size; 0.85/size guarantees zero missed edges
    thresh = 0.85 * inv

    out = bytearray(size * size * 4)
    solid_prim = bytes((pr, pg, pb, 255))
    solid_acc = bytes((ar, ag, ab, 255))
    solid_soft = bytes((ar, ag, ab, 89))

    for py in range(size):
        cy = (py + 0.5) * inv
        if cy < 0.06 or cy > 0.94:
            continue
        row_off = py * size * 4
        for px in range(size):
            cx = (px + 0.5) * inv
            if cx < 0.06 or cx > 0.94:
                continue
            d_prim, d_acc, d_soft = evaluator(cx, cy)
            if d_prim > thresh and d_acc > thresh and d_soft > thresh:
                continue
            o = row_off + px * 4
            if d_acc < -thresh:
                out[o:o + 4] = solid_acc
                continue
            if d_prim < -thresh and d_acc > thresh:
                out[o:o + 4] = solid_prim
                continue
            if d_soft < -thresh and d_prim > thresh and d_acc > thresh:
                out[o:o + 4] = solid_soft
                continue

            acc_r = acc_g = acc_b = acc_a = 0.0
            for oy in sub_offsets:
                sy = cy + oy
                for ox in sub_offsets:
                    dp, da, ds = evaluator(cx + ox, sy)
                    if da <= 0.0:
                        acc_r += far
                        acc_g += fag
                        acc_b += fab
                        acc_a += 1.0
                    elif dp <= 0.0:
                        acc_r += fpr
                        acc_g += fpg
                        acc_b += fpb
                        acc_a += 1.0
                    elif ds <= 0.0:
                        acc_r += sar
                        acc_g += sag
                        acc_b += sab
                        acc_a += 0.35
            if acc_a > 0.0:
                inv_a = 1.0 / acc_a
                out[o] = int(acc_r * inv_a + 0.5)
                out[o + 1] = int(acc_g * inv_a + 0.5)
                out[o + 2] = int(acc_b * inv_a + 0.5)
                out[o + 3] = int(255.0 * acc_a / ss_sq + 0.5)

    result = bytes(out)
    if len(_GLYPH_CACHE) >= _MAX_CACHE_ENTRIES:
        _GLYPH_CACHE.clear()
    _GLYPH_CACHE[cache_key] = result
    return result


def render_glyph_png(motif: str, size: int, label: str = "") -> bytes:
    """Render *motif* as a transparent PNG of ``size x size`` pixels."""
    return gfx.png_encode(size, size, render_glyph_rgba(motif, size, label), channels=4)


def _render_tile_analytical(
    size: int,
    evaluator: Callable[[float, float], tuple[float, float, float]],
    tile_top: Color,
    tile_bottom: Color,
    primary: Color,
    accent: Color,
) -> bytes:
    """Fast analytical SDF anti-aliased tile renderer for large sizes (>= 96 px)."""
    t_r0, t_g0, t_b0 = tile_top
    t_r1, t_g1, t_b1 = tile_bottom
    d_tr, d_tg, d_tb = t_r1 - t_r0, t_g1 - t_g0, t_b1 - t_b0
    pr, pg, pb = primary
    ar, ag, ab = accent

    inv = 1.0 / size
    inv_scale = 1.0 / 0.88
    eff_size = size * 0.88
    half_ext = 0.47
    radius = 0.22
    core_ext = half_ext - radius
    border_w = max(0.016, 1.15 * inv)

    out = bytearray(size * size * 4)
    for py in range(size):
        cy = (py + 0.5) * inv
        dy_box = abs(cy - 0.5) - core_ext
        oy = dy_box if dy_box > 0.0 else 0.0
        gy = (cy - 0.5) * inv_scale + 0.5
        in_glyph_y = 0.06 <= gy <= 0.94
        sheen_base = 0.22 * max(0.0, 1.0 - cy * 1.35) + 0.07
        row_off = py * size * 4

        for px in range(size):
            cx = (px + 0.5) * inv
            dx_box = abs(cx - 0.5) - core_ext
            ox = dx_box if dx_box > 0.0 else 0.0
            d_tile = math.hypot(ox, oy) + min(max(dx_box, dy_box), 0.0) - radius
            cov_tile = 0.5 - d_tile * size
            if cov_tile <= 0.0:
                continue
            if cov_tile > 1.0:
                cov_tile = 1.0

            t = 0.5 * (cx + cy)
            br = t_r0 + d_tr * t
            bg = t_g0 + d_tg * t
            bb = t_b0 + d_tb * t
            if d_tile > -border_w:
                br += (255.0 - br) * sheen_base
                bg += (255.0 - bg) * sheen_base
                bb += (255.0 - bb) * sheen_base

            if in_glyph_y:
                gx = (cx - 0.5) * inv_scale + 0.5
                if 0.06 <= gx <= 0.94:
                    dp, da, ds = evaluator(gx, gy)
                    if ds < inv_scale * inv:
                        c_s = 0.5 - ds * eff_size
                        if c_s > 0.0:
                            a_s = 0.35 if c_s >= 1.0 else 0.35 * c_s
                            inv_as = 1.0 - a_s
                            br = br * inv_as + ar * a_s
                            bg = bg * inv_as + ag * a_s
                            bb = bb * inv_as + ab * a_s
                    if dp < inv_scale * inv:
                        c_p = 0.5 - dp * eff_size
                        if c_p >= 1.0:
                            br, bg, bb = float(pr), float(pg), float(pb)
                        elif c_p > 0.0:
                            inv_ap = 1.0 - c_p
                            br = br * inv_ap + pr * c_p
                            bg = bg * inv_ap + pg * c_p
                            bb = bb * inv_ap + pb * c_p
                    if da < inv_scale * inv:
                        c_a = 0.5 - da * eff_size
                        if c_a >= 1.0:
                            br, bg, bb = float(ar), float(ag), float(ab)
                        elif c_a > 0.0:
                            inv_aa = 1.0 - c_a
                            br = br * inv_aa + ar * c_a
                            bg = bg * inv_aa + ag * c_a
                            bb = bb * inv_aa + ab * c_a

            o = row_off + px * 4
            out[o] = int(br + 0.5)
            out[o + 1] = int(bg + 0.5)
            out[o + 2] = int(bb + 0.5)
            out[o + 3] = int(cov_tile * 255.0 + 0.5)
    return bytes(out)


def render_tile_rgba(motif: str, size: int, label: str = "") -> bytes:
    """Render a full squircle icon tile with gradient, top sheen, and *motif* artwork."""
    if size <= 0:
        raise ValueError("size must be positive")
    canonical, evaluator, _ = _resolve_motif_and_eval(motif, label)
    tile_top, tile_bottom, primary, accent = motif_palette(canonical, label)
    if size > 96:
        return _render_tile_analytical(size, evaluator, tile_top, tile_bottom, primary, accent)

    t_r0, t_g0, t_b0 = tile_top
    t_r1, t_g1, t_b1 = tile_bottom
    d_tr, d_tg, d_tb = t_r1 - t_r0, t_g1 - t_g0, t_b1 - t_b0
    pr, pg, pb = primary
    ar, ag, ab = accent
    fpr, fpg, fpb = float(pr), float(pg), float(pb)
    far, fag, fab = float(ar), float(ag), float(ab)

    ss = 4 if size <= 48 else 3
    ss_sq = ss * ss
    inv = 1.0 / size
    sub_step = inv / ss
    sub_offsets = tuple((s + 0.5) * sub_step - 0.5 * inv for s in range(ss))
    # Motif sits inside the squircle at 0.88 scale around (0.5, 0.5)
    inv_scale = 1.0 / 0.88
    thresh_tile = 0.85 * inv
    thresh_glyph = 0.85 * inv * inv_scale

    radius = 0.22
    half_ext = 0.47
    core_ext = half_ext - radius
    border_w = max(0.016, 1.15 * inv)

    out = bytearray(size * size * 4)
    solid_prim = bytes((pr, pg, pb, 255))
    solid_acc = bytes((ar, ag, ab, 255))

    for py in range(size):
        cy = (py + 0.5) * inv
        row_off = py * size * 4
        dy_c = abs(cy - 0.5) - core_ext
        oy_c = dy_c if dy_c > 0.0 else 0.0
        gy = (cy - 0.5) * inv_scale + 0.5

        for px in range(size):
            cx = (px + 0.5) * inv
            dx_c = abs(cx - 0.5) - core_ext
            ox_c = dx_c if dx_c > 0.0 else 0.0
            d_tile = math.hypot(ox_c, oy_c) + min(max(dx_c, dy_c), 0.0) - radius
            if d_tile > thresh_tile:
                continue

            o = row_off + px * 4
            gx = (cx - 0.5) * inv_scale + 0.5
            d_prim, d_acc, d_soft = evaluator(gx, gy)

            if d_tile < -thresh_tile - border_w:
                if d_acc < -thresh_glyph:
                    out[o:o + 4] = solid_acc
                    continue
                if d_prim < -thresh_glyph and d_acc > thresh_glyph:
                    out[o:o + 4] = solid_prim
                    continue
                if d_prim > thresh_glyph and d_acc > thresh_glyph and d_soft > thresh_glyph:
                    t = 0.5 * (cx + cy)
                    out[o] = int(t_r0 + d_tr * t + 0.5)
                    out[o + 1] = int(t_g0 + d_tg * t + 0.5)
                    out[o + 2] = int(t_b0 + d_tb * t + 0.5)
                    out[o + 3] = 255
                    continue

            acc_r = acc_g = acc_b = acc_a = 0.0
            for oy in sub_offsets:
                sy = cy + oy
                sgy = (sy - 0.5) * inv_scale + 0.5
                sdy = abs(sy - 0.5) - core_ext
                soy = sdy if sdy > 0.0 else 0.0
                for ox in sub_offsets:
                    sx = cx + ox
                    sdx = abs(sx - 0.5) - core_ext
                    sox = sdx if sdx > 0.0 else 0.0
                    dt = math.hypot(sox, soy) + min(max(sdx, sdy), 0.0) - radius
                    if dt > 0.0:
                        continue
                    t = 0.5 * (sx + sy)
                    br = t_r0 + d_tr * t
                    bg = t_g0 + d_tg * t
                    bb = t_b0 + d_tb * t
                    if dt > -border_w:
                        sheen = 0.22 * max(0.0, 1.0 - sy * 1.35) + 0.07
                        br += (255.0 - br) * sheen
                        bg += (255.0 - bg) * sheen
                        bb += (255.0 - bb) * sheen
                    sgx = (sx - 0.5) * inv_scale + 0.5
                    dp, da, ds = evaluator(sgx, sgy)
                    if da <= 0.0:
                        acc_r += far
                        acc_g += fag
                        acc_b += fab
                    elif dp <= 0.0:
                        acc_r += fpr
                        acc_g += fpg
                        acc_b += fpb
                    elif ds <= 0.0:
                        acc_r += br * 0.65 + far * 0.35
                        acc_g += bg * 0.65 + fag * 0.35
                        acc_b += bb * 0.65 + fab * 0.35
                    else:
                        acc_r += br
                        acc_g += bg
                        acc_b += bb
                    acc_a += 1.0
            if acc_a > 0.0:
                inv_a = 1.0 / acc_a
                out[o] = int(acc_r * inv_a + 0.5)
                out[o + 1] = int(acc_g * inv_a + 0.5)
                out[o + 2] = int(acc_b * inv_a + 0.5)
                out[o + 3] = int(255.0 * acc_a / ss_sq + 0.5)

    return bytes(out)


def _dib(size: int, rgba: bytes) -> bytes:
    """ICO-style bitmap: BITMAPINFOHEADER (height doubled), bottom-up BGRA, 1-bit AND mask."""
    header = struct.pack("<IiiHHIIiiII", 40, size, size * 2, 1, 32, 0, 0, 0, 0, 0, 0)
    bgra = bytearray(rgba)
    bgra[0::4], bgra[2::4] = bgra[2::4], bgra[0::4]
    row_bytes = size * 4
    flipped = b"".join(bgra[y * row_bytes:(y + 1) * row_bytes] for y in range(size - 1, -1, -1))
    mask_row = ((size + 31) // 32) * 4
    return header + flipped + bytes(mask_row * size)


def build_motif_ico(
    motif: str,
    label: str = "",
    sizes: tuple[int, ...] = (16, 24, 32, 48, 64, 128, 256),
) -> bytes:
    """Pack a multi-size Windows ``.ico`` file for *motif*."""
    frames: list[tuple[int, bytes]] = []
    for size in sizes:
        rgba = render_tile_rgba(motif, size, label)
        data = gfx.png_encode(size, size, rgba, channels=4) if size >= 256 else _dib(size, rgba)
        frames.append((size, data))
    header = struct.pack("<HHH", 0, 1, len(frames))
    offset = 6 + 16 * len(frames)
    entries = bytearray()
    for size, data in frames:
        entries += struct.pack("<BBBBHHII", size % 256, size % 256, 0, 0, 1, 32, len(data), offset)
        offset += len(data)
    return header + bytes(entries) + b"".join(data for _, data in frames)


def write_all_icos(out_dir: Path | str) -> list[Path]:
    """Write ``<motif>.ico`` for every canonical motif in :data:`MOTIFS`."""
    target_dir = Path(out_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for motif in MOTIFS:
        path = target_dir / f"{motif}.ico"
        path.write_bytes(build_motif_ico(motif, label="A" if motif == "monogram" else ""))
        written.append(path)
    return written


def main(argv: Optional[list[str]] = None) -> int:
    """CLI entry point for generating motif ``.ico`` files."""
    parser = argparse.ArgumentParser(description="Generate procedural SDF vector .ico files.")
    parser.add_argument("--write-icos", metavar="DIR", help="Write all motif .ico files into DIR.")
    args = parser.parse_args(argv)
    if args.write_icos:
        paths = write_all_icos(args.write_icos)
        print(f"wrote {len(paths)} icons to {args.write_icos}")
        return 0
    parser.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())

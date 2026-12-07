"""Colours and restrained category accents for the light and dark Launchpad themes."""
from __future__ import annotations

import zlib
from dataclasses import dataclass


@dataclass(frozen=True)
class Palette:
    name: str
    dark: bool
    window: str        # window canvas background
    card: str          # list-view app row / dialogs
    card_border: str
    card_hover: str
    card_hover_border: str
    card_pressed: str
    text: str
    muted: str
    accent: str        # primary button + focus ring
    accent_hover: str
    accent_pressed: str
    on_accent: str     # text on the primary button
    secondary: str     # secondary button fill
    secondary_hover: str
    secondary_pressed: str
    running: str       # running indicator dot / label
    error: str
    keycap: str
    keycap_border: str
    danger: str        # armed "Confirm" / "Click again to stop" button
    danger_hover: str
    danger_pressed: str
    on_danger: str
    tile_top: str = "#171c26"
    tile_bottom: str = "#131720"
    tile_hover_top: str = "#1f2634"
    tile_hover_bottom: str = "#191f2b"
    tile_pressed_top: str = "#11151d"
    tile_pressed_bottom: str = "#0e1219"
    tile_border: str = "#222938"
    tile_hover_border: str = "#384359"
    running_border: str = "#10b981"
    pill_bg: str = "#10141c"
    pill_border: str = "#333d52"
    section_text: str = "#8a96ab"
    section_line: str = "#1f2634"
    # Layered tonal chrome & telemetry surfaces
    surface: str = "#11151e"
    surface_alt: str = "#161b26"
    hairline: str = "#1f2634"
    chip_bg: str = "#151a24"
    chip_border: str = "#232a3a"
    chip_hover: str = "#1d2433"
    chip_active_bg: str = "#1e293b"
    chip_active_border: str = "#38bdf8"
    chip_active_text: str = "#f1f5f9"
    icon_well: str = "#1b2230"
    icon_well_hover: str = "#222b3d"
    icon_well_border: str = "#283144"
    subtle: str = "#525e73"
    warn: str = "#f59e0b"
    hot: str = "#f87171"
    cool: str = "#34d399"
    scroll_track: str = "#12161f"
    scroll_thumb: str = "#2d364a"
    scroll_thumb_hover: str = "#475569"


LIGHT = Palette(
    name="light", dark=False,
    window="#eef2f6",
    card="#ffffff", card_border="#d8dfe9",
    card_hover="#f8fafd", card_hover_border="#b5c3d8",
    card_pressed="#eaf0f7",
    text="#0f172a", muted="#5b667a",
    accent="#0284c7", accent_hover="#0369a1", accent_pressed="#075985", on_accent="#ffffff",
    secondary="#ffffff", secondary_hover="#f3f6fa", secondary_pressed="#e7ecf3",
    running="#059669", error="#dc2626",
    keycap="#f1f5f9", keycap_border="#d1d9e4",
    danger="#dc2626", danger_hover="#ef4444", danger_pressed="#b91c1c", on_danger="#ffffff",
    tile_top="#ffffff", tile_bottom="#f8fafc",
    tile_hover_top="#ffffff", tile_hover_bottom="#f1f5fb",
    tile_pressed_top="#e9eff6", tile_pressed_bottom="#e2e9f3",
    tile_border="#d9e0ea", tile_hover_border="#9eb3ce",
    running_border="#10b981",
    pill_bg="#ffffff", pill_border="#cbd5e1",
    section_text="#475569", section_line="#d8dfe9",
    surface="#ffffff",
    surface_alt="#f3f6fa",
    hairline="#dde3ec",
    chip_bg="#f4f6fa",
    chip_border="#d8dfe9",
    chip_hover="#e9eef5",
    chip_active_bg="#e0f2fe",
    chip_active_border="#0284c7",
    chip_active_text="#0c4a6e",
    icon_well="#f1f5f9",
    icon_well_hover="#e8eef6",
    icon_well_border="#d9e1ec",
    subtle="#94a3b8",
    warn="#d97706",
    hot="#dc2626",
    cool="#059669",
    scroll_track="#e6ebf2",
    scroll_thumb="#b8c4d4",
    scroll_thumb_hover="#8fa1b8",
)

DARK = Palette(
    name="dark", dark=True,
    window="#0c0f15",
    card="#151a24", card_border="#222a3a",
    card_hover="#1c2331", card_hover_border="#364259",
    card_pressed="#11151e",
    text="#edf2f7", muted="#8b96aa",
    accent="#0ea5e9", accent_hover="#38bdf8", accent_pressed="#0284c7", on_accent="#031926",
    secondary="#161b26", secondary_hover="#1f2636", secondary_pressed="#121620",
    running="#34d399", error="#f87171",
    keycap="#11151d", keycap_border="#283144",
    danger="#e11d48", danger_hover="#f43f5e", danger_pressed="#be123c", on_danger="#ffffff",
    tile_top="#161b25", tile_bottom="#12161f",
    tile_hover_top="#1e2534", tile_hover_bottom="#181e2b",
    tile_pressed_top="#10141c", tile_pressed_bottom="#0d1118",
    tile_border="#212838", tile_hover_border="#39455e",
    running_border="#10b981",
    pill_bg="#0e121a", pill_border="#364156",
    section_text="#8a96ab", section_line="#1e2534",
    surface="#10141d",
    surface_alt="#161b26",
    hairline="#1e2534",
    chip_bg="#141923",
    chip_border="#232b3c",
    chip_hover="#1c2332",
    chip_active_bg="#122738",
    chip_active_border="#38bdf8",
    chip_active_text="#e0f2fe",
    icon_well="#1b2231",
    icon_well_hover="#232c40",
    icon_well_border="#293347",
    subtle="#525f76",
    warn="#f59e0b",
    hot="#f87171",
    cool="#34d399",
    scroll_track="#0f131b",
    scroll_thumb="#283246",
    scroll_thumb_hover="#42516e",
)

# Curated category accents (dark, light) — restrained studio tones.
_CAT_DARK = ("#38bdf8", "#f59e0b", "#34d399", "#60a5fa", "#2dd4bf", "#fb7185")
_CAT_LIGHT = ("#0284c7", "#d97706", "#059669", "#2563eb", "#0d9488", "#e11d48")

_CAT_RULES: tuple[tuple[tuple[str, ...], int], ...] = (
    (("dashboard", "dashboards", "home", "hub", "monitor", "status", "control", "system"), 0),  # sky
    (("game", "games", "play", "ai", "sim", "arena", "lab", "3d"), 1),                          # amber
    (("screener", "screen", "doc", "docs", "sheet", "data", "finance", "read", "report", "note"), 2),  # emerald
    (("tool", "tools", "daily", "util", "utils", "dev", "code", "work", "app", "apps"), 3),     # cobalt
    (("cloud", "net", "sync", "server", "api", "web"), 4),                                      # teal
    (("media", "audio", "video", "music", "photo", "cam", "art"), 5),                           # coral
)


def category_accent(group: str, dark: bool = True) -> str:
    """Return a clean, deterministic accent hex colour for a category header/chip."""
    table = _CAT_DARK if dark else _CAT_LIGHT
    low = (group or "").strip().lower()
    if not low:
        return table[0]
    tokens = {tok for tok in "".join(ch if ch.isalnum() else " " for ch in low).split() if tok}
    for keywords, idx in _CAT_RULES:
        if tokens.intersection(keywords):
            return table[idx]
    for keywords, idx in _CAT_RULES:
        if any(len(k) >= 4 and k in low for k in keywords):
            return table[idx]
    idx = zlib.crc32(low.encode("utf-8")) % len(table)
    return table[idx]


def palette_for(dark: bool) -> Palette:
    return DARK if dark else LIGHT

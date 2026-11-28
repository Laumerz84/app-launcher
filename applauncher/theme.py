"""Colours for the light and dark looks (Windows 11 style)."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Palette:
    name: str
    dark: bool
    window: str        # window background
    card: str          # app row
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
    running: str       # the "running" dot / label
    error: str
    keycap: str
    keycap_border: str
    danger: str        # the armed "Click again to stop" button
    danger_hover: str
    danger_pressed: str
    on_danger: str
    tile_top: str = "#2c3038"
    tile_bottom: str = "#22252c"
    tile_hover_top: str = "#363b45"
    tile_hover_bottom: str = "#2a2e37"
    tile_pressed_top: str = "#20232a"
    tile_pressed_bottom: str = "#1b1e24"
    tile_border: str = "#393e4a"
    tile_hover_border: str = "#556070"
    running_border: str = "#2d6a4f"
    pill_bg: str = "#181a20"
    pill_border: str = "#464d5b"
    section_text: str = "#8b93a1"
    section_line: str = "#2d313a"


LIGHT = Palette(
    name="light", dark=False,
    window="#f3f4f6",
    card="#ffffff", card_border="#e2e5ec",
    card_hover="#f9fbfe", card_hover_border="#c5d3e8",
    card_pressed="#eef3fa",
    text="#18181b", muted="#5f6368",
    accent="#0067c0", accent_hover="#1975c9", accent_pressed="#005399", on_accent="#ffffff",
    secondary="#ffffff", secondary_hover="#f6f7f9", secondary_pressed="#eceef2",
    running="#15803d", error="#c42b1c",
    keycap="#f3f4f6", keycap_border="#dadce0",
    danger="#c42b1c", danger_hover="#d13a2b", danger_pressed="#a52315", on_danger="#ffffff",
    tile_top="#ffffff", tile_bottom="#f5f7fa",
    tile_hover_top="#ffffff", tile_hover_bottom="#edf3fc",
    tile_pressed_top="#e9eef6", tile_pressed_bottom="#e2e8f2",
    tile_border="#dce1ea", tile_hover_border="#b4c5de",
    running_border="#4ade80",
    pill_bg="#ffffff", pill_border="#cbd5e1",
    section_text="#64748b", section_line="#e2e8f0",
)

DARK = Palette(
    name="dark", dark=True,
    window="#1b1d22",
    card="#262930", card_border="#363a44",
    card_hover="#2f333c", card_hover_border="#4d5565",
    card_pressed="#22252b",
    text="#f3f4f6", muted="#9ca3af",
    accent="#4cc2ff", accent_hover="#6bcdff", accent_pressed="#3aa5dc", on_accent="#00263d",
    secondary="#282b33", secondary_hover="#323640", secondary_pressed="#23262d",
    running="#4ade80", error="#ff8a80",
    keycap="#22252c", keycap_border="#414652",
    danger="#ef4444", danger_hover="#f87171", danger_pressed="#dc2626", on_danger="#ffffff",
    tile_top="#2d313a", tile_bottom="#22252c",
    tile_hover_top="#383d48", tile_hover_bottom="#2b2f38",
    tile_pressed_top="#20232a", tile_pressed_bottom="#1c1e24",
    tile_border="#3b404d", tile_hover_border="#586376",
    running_border="#34d399",
    pill_bg="#181a20", pill_border="#485060",
    section_text="#8b93a2", section_line="#2d313a",
)


def palette_for(dark: bool) -> Palette:
    return DARK if dark else LIGHT

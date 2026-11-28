"""The launcher window (tkinter).

Supports two views (saved in ``layout.view``, defaulting to ``"icons"``):
- ``"icons"``: sleek Launchpad-style squircle icon-tile grid with 4x-supersampled SDF
  vector icons, optional category section headers (``group``), ``▾`` sub-menus (``menu``),
  top-right live running glow badge, hover/two-click zero-shift ``Stop`` overlay, and a
  ``Drawer (N)`` popover for hidden apps (``hidden: true``).
- ``"cards"``: classic compact horizontal rows.
"""
from __future__ import annotations

import argparse
import logging
import logging.handlers
import os
import sys
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
from dataclasses import dataclass
from pathlib import Path
from tkinter import messagebox
from typing import Callable, Optional

from . import commands, config, gfx, icons, procs, props, usage, winutil
from . import stop as stopmod
from .commands import LaunchError
from .config import App
from .theme import Palette, palette_for

HERE = Path(__file__).resolve().parent.parent
DEFAULT_APPS = HERE / "apps.json"
ICON_FILE = HERE / "launcher.ico"
LOG_FILE = HERE / "launcher.log"

log = logging.getLogger("applauncher")

# Classic card layout in logical pixels at 100% display scaling.
W = 360
PAD = 16
ROW_H = 56
GAP = 8
RADIUS = 10
ICON = 32
BTN_H = 40
BAR_PAD = 12
STATUS_H = 38
DOT = 9
KEYCAP = 22
MIN_CARD = 260                     # cards never get narrower; a wider window fits more columns
STOP_W, STOP_H = 52, 26            # the small "Stop" pill on a running card
ARMED_W, ARMED_H = 72, 36          # after the first click: "Click again to stop"
STOPPING_W = 68

# Sleek squircle icon-grid layout in logical pixels at 100% display scaling.
W_ICONS = 580                      # fits 5 icon columns comfortably out of the box
MIN_W_ICONS = 340                  # fits 3 icon columns minimum
TILE_W = 98
TILE_H = 108
TILE_GAP_X = 8
TILE_GAP_Y = 10
SQUIRCLE = 60
SQUIRCLE_R = 15
TILE_ART = 38
TILE_DOT = 12
TILE_STOP_W, TILE_STOP_H = 50, 20
TILE_ARMED_W, TILE_ARMED_H = 64, 22
TILE_STOPPING_W = 68
MENU_BADGE_W, MENU_BADGE_H = 18, 16
SECTION_H = 22
SECTION_GAP_TOP = 10
SECTION_GAP_BOTTOM = 6

RESIZE_MS = 120                    # wait for the drag to pause before re-laying out
ARM_MS = 3000                      # how long the first click stays armed
CLOSE_GRACE_S = 6.0                # closing the window waits this long for a stop in progress
RUNNING_EVERY_MS = 3000
FILE_EVERY_MS = 1500
HINT_DELAY_OK = 4500
HINT_DELAY_ERR = 12000


def blend(a: str, b: str, t: float) -> str:
    ra, rb = gfx.hex_to_rgb(a), gfx.hex_to_rgb(b)
    return gfx.rgb_to_hex(tuple(round(x * (1 - t) + y * t) for x, y in zip(ra, rb)))  # type: ignore[arg-type]


@dataclass
class _Row:
    y: int
    x: int = 0
    w: int = 0
    h: int = 0
    sx: int = 0
    sy: int = 0
    bg: int = 0
    sub: int = 0
    dot: int = 0
    stop_img: int = 0
    stop_txt: int = 0
    stop_right: int = 0     # right edge of the Stop pill in cards mode
    dot_x: int = 0
    sub_w: int = 999
    detectable: bool = False
    has_menu: bool = False
    menu_img: int = 0
    menu_txt: int = 0
    label_id: int = 0


class LauncherApp:
    """One launcher window. Dependencies (process scan, launch, editor) can be injected for tests."""

    def __init__(self, root: tk.Tk, apps_path: Path | str = DEFAULT_APPS, *,
                 scan: Callable[[], Optional[list]] = procs.list_processes,
                 launch_fn: Callable[[App], object] = commands.launch_app,
                 edit_fn: Callable[[str], object] = commands.open_in_editor,
                 stop_fn: Optional[Callable[[App, list], "stopmod.StopResult"]] = None,
                 dark: Optional[bool] = None, ico_path: Optional[Path | str] = ICON_FILE,
                 threaded: bool = True, timers: bool = True, title: str = winutil.WINDOW_TITLE,
                 view: Optional[str] = None) -> None:
        self.root = root
        self.apps_path = Path(apps_path)
        self.scan = scan
        self.launch_fn = launch_fn
        self.edit_fn = edit_fn
        self.stop_fn = stop_fn or (lambda app, apps: stopmod.stop_app(app, apps, scan=self.scan))
        self.threaded = threaded
        self._forced_dark = dark
        self._forced_view = view if view in ("icons", "cards") else None
        self._file_theme = "system"

        self.all_apps: list[App] = []
        self.apps: list[App] = []
        self.hidden_apps: list[App] = []
        self.states: list[Optional[bool]] = []
        self.rows: list[_Row] = []
        self._content_h: int = 0
        self.cursor: Optional[int] = None          # keyboard selection
        self.hover: Optional[tuple] = None          # ("row", i) | ("stop", i) | ("menu", i) | ("add",) | ...
        self.pressed: Optional[tuple] = None
        self.armed: Optional[int] = None            # row whose Stop was clicked once
        self._armed_app: Optional[App] = None
        self._armed_after: Optional[str] = None
        self._stopping: list[App] = []              # stops in progress
        self._stop_results: list = []               # (app, StopResult) handed over by worker threads
        self._stop_threads: list[threading.Thread] = []
        self.callback_errors = 0
        self.file_message = ("", "hint")             # (text, kind) shown while nothing else is
        self._file_stamp: Optional[tuple] = None
        self._status_after: Optional[str] = None
        self._timers: set[str] = set()
        self._scanning = False
        self._scan_result = None
        self._closed = False
        self._drawn = False
        self._icon_cache: dict[tuple, Optional[tk.PhotoImage]] = {}
        self._images: dict[str, tk.PhotoImage] = {}
        self._keep: list[tk.PhotoImage] = []
        self._btn_rects: dict[str, tuple[int, int, int, int]] = {}
        self._drawer_win: Optional[tk.Toplevel] = None

        root.title(title)
        root.resizable(True, True)
        if ico_path and os.path.isfile(str(ico_path)):
            try:
                root.iconbitmap(default=str(ico_path))
            except tk.TclError:
                pass
        self.ico_path = str(ico_path) if ico_path else ""
        root.report_callback_exception = self._on_callback_error

        self.s = max(1.0, root.winfo_fpixels("1i") / 96.0)
        self._make_fonts()
        first = config.load_apps(self.apps_path)
        self._file_theme = first.theme
        self._layout = dict(first.layout)
        saved_view = self._layout.get("view", "icons")
        self.view = self._forced_view or (saved_view if saved_view in ("icons", "cards") else "icons")
        default_w = W_ICONS if self.view == "icons" else W
        min_w = MIN_W_ICONS if self.view == "icons" else W
        self.view_w = max(self.px(min_w), self.px(self._layout.get("width", default_w)))
        self._fit_height = "height" not in self._layout
        self._set_size: Optional[tuple[int, int]] = None
        self._resize_after: Optional[str] = None
        self.cols, self.card_w = 1, self.px(TILE_W if self.view == "icons" else (W - 2 * PAD))
        self.pal: Palette = palette_for(self._is_dark())
        root.configure(bg=self.pal.window)
        self._apply_minsize()

        self.list = tk.Canvas(root, highlightthickness=0, bd=0, bg=self.pal.window, takefocus=0)
        self.bar = tk.Canvas(root, highlightthickness=0, bd=0, bg=self.pal.window, takefocus=0)
        self.bar.pack(side="bottom", fill="x")
        self.list.pack(side="top", fill="both", expand=True)

        self._bind()
        self._build_images()
        self.reload(force=True)
        if not self._drawn:
            self._draw_rows()
        self._draw_bar()
        self._resize(first=True)
        self.show_hint()
        if timers:
            self._later(FILE_EVERY_MS, self._file_tick)
            self._later(RUNNING_EVERY_MS, self._running_tick)
        self.refresh_running()

    def _apply_minsize(self) -> None:
        min_w = MIN_W_ICONS if self.view == "icons" else W
        unit_h = TILE_H if self.view == "icons" else ROW_H
        self.root.minsize(self.px(min_w), self.px(unit_h + 2 * PAD + BAR_PAD + BTN_H + STATUS_H))

    # ------------------------------------------------------------------ small helpers
    def _later(self, ms: int, fn: Callable[[], None]) -> str:
        holder: list[str] = []

        def run() -> None:
            self._timers.discard(holder[0])
            if not self._closed:
                fn()

        holder.append(self.root.after(ms, run))
        self._timers.add(holder[0])
        return holder[0]

    def _cancel(self, after_id: Optional[str]) -> None:
        if after_id:
            self._timers.discard(after_id)
            try:
                self.root.after_cancel(after_id)
            except (tk.TclError, ValueError):
                pass

    def px(self, n: float) -> int:
        return int(round(n * self.s))

    def _is_dark(self) -> bool:
        if self._forced_dark is not None:
            return self._forced_dark
        if self._file_theme != "system":
            return self._file_theme == "dark"
        return winutil.system_uses_dark_theme()

    def _make_fonts(self) -> None:
        families = set(tkfont.families(self.root))
        semi = "Segoe UI Semibold" if "Segoe UI Semibold" in families else "Segoe UI"
        base = "Segoe UI" if "Segoe UI" in families else tkfont.nametofont("TkDefaultFont").actual("family")
        weight = "normal" if semi != base else "bold"
        self.f_name = tkfont.Font(root=self.root, family=semi, size=10, weight=weight)
        self.f_tile = tkfont.Font(root=self.root, family=semi, size=9, weight=weight)
        self.f_section = tkfont.Font(root=self.root, family=semi, size=8, weight=weight)
        self.f_sub = tkfont.Font(root=self.root, family=base, size=8)
        self.f_btn = tkfont.Font(root=self.root, family=semi, size=10, weight=weight)
        self.f_btn_sm = tkfont.Font(root=self.root, family=semi, size=9, weight=weight)
        self.f_key = tkfont.Font(root=self.root, family=base, size=8)
        self.f_status = tkfont.Font(root=self.root, family=base, size=9)
        self.f_badge = tkfont.Font(root=self.root, family=semi, size=13, weight=weight)
        self.f_stop = tkfont.Font(root=self.root, family=semi, size=8, weight=weight)

    def _photo(self, png: bytes) -> tk.PhotoImage:
        return tk.PhotoImage(master=self.root, data=gfx.png_b64(png))

    def _fit(self, text: str, font: tkfont.Font, max_w: int) -> str:
        if font.measure(text) <= max_w:
            return text
        while text and font.measure(text + "…") > max_w:
            text = text[:-1]
        return text.rstrip() + "…"

    def _fit_tile_label(self, text: str, max_w: int) -> str:
        """Fit a tile label onto 1 or at most 2 clean balanced lines within *max_w*."""
        text = " ".join(text.split())
        if not text:
            return ""
        if self.f_tile.measure(text) <= max_w:
            return text
        words = text.split(" ")
        if len(words) >= 2:
            line1 = ""
            split_at = 0
            for idx, word in enumerate(words):
                cand = word if not line1 else f"{line1} {word}"
                if self.f_tile.measure(cand) <= max_w:
                    line1 = cand
                    split_at = idx + 1
                else:
                    break
            if split_at == 0:
                line1 = self._fit(words[0], self.f_tile, max_w)
                rest = " ".join(words[1:])
            else:
                rest = " ".join(words[split_at:])
            if not rest:
                return line1
            line2 = self._fit(rest, self.f_tile, max_w)
            return f"{line1}\n{line2}"
        return self._fit(text, self.f_tile, max_w)

    # ------------------------------------------------------------------ partitioning & groups
    def _partition_apps(self, all_apps: list[App]) -> tuple[list[App], list[App]]:
        hidden = [a for a in all_apps if getattr(a, "hidden", False)]
        visible = [a for a in all_apps if not getattr(a, "hidden", False)]
        if self.view == "icons" and any(getattr(a, "group", "") for a in visible):
            groups: dict[str, list[App]] = {}
            for a in visible:
                g = getattr(a, "group", "").strip() or "Apps"
                groups.setdefault(g, []).append(a)
            ordered: list[App] = []
            for items in groups.values():
                ordered.extend(items)
            visible = ordered
        return visible, hidden

    def _sections(self) -> list[tuple[Optional[str], list[int]]]:
        """Return [(header_or_None, [indices_into_self_apps])] for icon-grid rendering."""
        if not self.apps:
            return []
        if not any(getattr(a, "group", "") for a in self.apps):
            return [(None, list(range(len(self.apps))))]
        out: list[tuple[Optional[str], list[int]]] = []
        seen: dict[str, list[int]] = {}
        for idx, app in enumerate(self.apps):
            g = getattr(app, "group", "").strip() or "Apps"
            if g not in seen:
                bucket: list[int] = []
                seen[g] = bucket
                out.append((g, bucket))
            seen[g].append(idx)
        return out

    # ------------------------------------------------------------------ images
    def _build_images(self) -> None:
        p, px = self.pal, self.px
        bg = gfx.hex_to_rgb(p.window)
        rgb = gfx.hex_to_rgb
        border = max(1, round(self.s))
        ring = border * 2
        r = px(RADIUS)
        self._compute_layout()
        rw, rh = self.card_w, px(ROW_H)
        images: dict[str, tk.PhotoImage] = {}
        drawer_count = len(self.hidden_apps)
        self._images_for = (self.view, self.card_w, self.view_w, drawer_count > 0)

        def rr(w, h, fill, edge=None, edge_w=0, radius=r, opaque=True):
            png = gfx.rounded_rect_png(w, h, radius, rgb(fill), bg if opaque else None,
                                       rgb(edge) if edge else None, edge_w)
            return self._photo(png)

        # Classic card row shapes
        cw = max(px(80), rw)
        images["row"] = rr(cw, rh, p.card, p.card_border, border)
        images["row_hover"] = rr(cw, rh, p.card_hover, p.card_hover_border, border)
        images["row_pressed"] = rr(cw, rh, p.card_pressed, p.card_hover_border, border)
        images["row_focus"] = rr(cw, rh, p.card, p.accent, ring)
        images["row_focus_hover"] = rr(cw, rh, p.card_hover, p.accent, ring)

        # Hero squircle shapes (4x supersampled SDF with vertical sheen)
        sq_sz, sq_r = px(SQUIRCLE), px(SQUIRCLE_R)

        def sq(top_c, bot_c, edge_c, edge_w=float(border), sheen=0.07):
            return self._photo(gfx.squircle_png(
                sq_sz, sq_r, rgb(top_c), rgb(bot_c), bg=bg,
                border=rgb(edge_c), border_w=edge_w, sheen=sheen,
            ))

        run_edge = blend(p.tile_border, p.running_border, 0.55)
        run_hover_edge = blend(p.tile_hover_border, p.running_border, 0.65)
        images["sq"] = sq(p.tile_top, p.tile_bottom, p.tile_border)
        images["sq_hover"] = sq(p.tile_hover_top, p.tile_hover_bottom, p.tile_hover_border, sheen=0.11)
        images["sq_pressed"] = sq(p.tile_pressed_top, p.tile_pressed_bottom, p.tile_hover_border, sheen=0.02)
        images["sq_focus"] = sq(p.tile_top, p.tile_bottom, p.accent, edge_w=float(ring))
        images["sq_focus_hover"] = sq(p.tile_hover_top, p.tile_hover_bottom, p.accent, edge_w=float(ring), sheen=0.11)
        images["sq_running"] = sq(p.tile_top, p.tile_bottom, run_edge)
        images["sq_running_hover"] = sq(p.tile_hover_top, p.tile_hover_bottom, run_hover_edge, sheen=0.11)

        # Bottom bar buttons (+ Add app, Edit list, optional Drawer (N))
        bh = px(BTN_H)
        br = px(8)
        drawer_w = px(116) if drawer_count > 0 else 0
        reserved_right = (drawer_w + px(8)) if drawer_w else 0
        avail_left = max(px(180), self.view_w - px(2 * PAD) - reserved_right)
        edit_w = min(px(124), max(px(84), (avail_left - px(8)) // 2))
        add_w = min(avail_left - px(8) - edit_w, px(180))
        add_w = max(px(108), add_w)
        btn_specs = [("add", add_w), ("edit", edit_w)]
        if drawer_w:
            btn_specs.append(("drawer", drawer_w))
        for name, bw in btn_specs:
            if name == "add":
                fills, edge = (p.accent, p.accent_hover, p.accent_pressed), None
            else:
                fills, edge = (p.secondary, p.secondary_hover, p.secondary_pressed), p.card_border
            images[name] = rr(bw, bh, fills[0], edge, border, br)
            images[f"{name}_hover"] = rr(bw, bh, fills[1], edge, border, br)
            images[f"{name}_pressed"] = rr(bw, bh, fills[2], edge, border, br)
            images[f"{name}_focus"] = rr(bw, bh, fills[0], p.text, ring, br)
        self._btn_w = {"add": add_w, "edit": edit_w, "drawer": drawer_w}

        images["keycap"] = rr(px(KEYCAP), px(KEYCAP), p.keycap, p.keycap_border, border, px(6), opaque=False)
        images["dot"] = self._photo(gfx.circle_png(px(DOT), rgb(p.running), None))
        images["tile_dot"] = self._photo(
            gfx.halo_dot_png(px(TILE_DOT), rgb(p.running), rgb(p.window), halo_w=max(1.5, 2.0 * self.s))
        )

        # Sub-menu '▾' micro-pill on top-left of squircle
        mw, mh = px(MENU_BADGE_W), px(MENU_BADGE_H)
        images["menu_badge"] = rr(mw, mh, p.pill_bg, p.pill_border, border, px(5), opaque=False)
        images["menu_badge_hover"] = rr(mw, mh, p.card_hover, p.accent, border, px(5), opaque=False)

        # Classic card Stop pills
        sw, sh, aw, ah, tw = px(STOP_W), px(STOP_H), px(ARMED_W), px(ARMED_H), px(STOPPING_W)
        tint = lambda amount: blend(p.card, p.danger, amount)   # noqa: E731
        images["stop"] = rr(sw, sh, p.card, p.card_border, border, sh // 2, opaque=False)
        images["stop_hover"] = rr(sw, sh, tint(0.10), p.danger, border, sh // 2, opaque=False)
        images["stop_pressed"] = rr(sw, sh, tint(0.22), p.danger, border, sh // 2, opaque=False)
        images["armed"] = rr(aw, ah, p.danger, None, 0, px(10), opaque=False)
        images["armed_hover"] = rr(aw, ah, p.danger_hover, None, 0, px(10), opaque=False)
        images["armed_pressed"] = rr(aw, ah, p.danger_pressed, None, 0, px(10), opaque=False)
        images["stopping"] = rr(tw, sh, p.card_pressed, p.card_border, border, sh // 2, opaque=False)

        # Icon-tile zero-shift Stop overlay pills
        tsw, tsh = px(TILE_STOP_W), px(TILE_STOP_H)
        taw, tah = px(TILE_ARMED_W), px(TILE_ARMED_H)
        ttw = px(TILE_STOPPING_W)
        ptint = lambda amount: blend(p.pill_bg, p.danger, amount)  # noqa: E731
        images["tile_stop"] = rr(tsw, tsh, p.pill_bg, p.pill_border, border, tsh // 2, opaque=False)
        images["tile_stop_hover"] = rr(tsw, tsh, ptint(0.16), p.danger, border, tsh // 2, opaque=False)
        images["tile_stop_pressed"] = rr(tsw, tsh, ptint(0.28), p.danger, border, tsh // 2, opaque=False)
        images["tile_armed"] = rr(taw, tah, p.danger, None, 0, tah // 2, opaque=False)
        images["tile_armed_hover"] = rr(taw, tah, p.danger_hover, None, 0, tah // 2, opaque=False)
        images["tile_armed_pressed"] = rr(taw, tah, p.danger_pressed, None, 0, tah // 2, opaque=False)
        images["tile_stopping"] = rr(ttw, tsh, p.pill_bg, p.pill_border, border, tsh // 2, opaque=False)

        self._stop_size = {"idle": (sw, sh), "armed": (aw, ah), "stopping": (tw, sh)}
        self._tile_stop_size = {"idle": (tsw, tsh), "armed": (taw, tah), "stopping": (ttw, tsh)}
        self._images = images
        self._icon_cache.clear()

    def _native_icon_spec(self, app: App) -> str:
        spec = app.icon
        if icons.parse_glyph_spec(spec) is not None:
            return ""
        if not spec:
            try:
                plan = commands.build_plan(app, check=False)
            except LaunchError:
                plan = None
            if plan and plan.mode == "exe" and os.path.basename(plan.exe).lower() not in procs.SCRIPT_HOSTS:
                spec = plan.exe
        return spec

    def _icon_image(self, app: App, size: Optional[int] = None) -> Optional[tk.PhotoImage]:
        """Real .ico/.exe/.dll icon at *size*, or None."""
        spec = self._native_icon_spec(app)
        if not spec:
            return None
        sz = size or self.px(ICON)
        key = ("ico", spec, sz)
        if key not in self._icon_cache:
            png = gfx.extract_icon_png(spec, sz)
            self._icon_cache[key] = self._photo(png) if png else None
        return self._icon_cache[key]

    def _tile_art_image(self, app: App) -> tk.PhotoImage:
        """Crisp 4x-supersampled artwork for a 60x60 Hero Squircle: glyph:<motif>, real .ico/.exe, or auto SDF glyph."""
        sz = self.px(TILE_ART)
        explicit_motif = icons.parse_glyph_spec(app.icon)
        if explicit_motif is not None:
            key = ("glyph", explicit_motif, app.display_name if explicit_motif == "monogram" else "", sz)
            if key not in self._icon_cache:
                self._icon_cache[key] = self._photo(icons.render_glyph_png(explicit_motif, sz, app.display_name))
            return self._icon_cache[key]  # type: ignore[return-value]

        real = self._icon_image(app, sz)
        if real is not None:
            return real

        motif = icons.auto_motif(app.name, app.command, app.args)
        key = ("glyph", motif, app.display_name if motif == "monogram" else "", sz)
        if key not in self._icon_cache:
            self._icon_cache[key] = self._photo(icons.render_glyph_png(motif, sz, app.display_name))
        return self._icon_cache[key]  # type: ignore[return-value]

    def _badge_image(self, name: str) -> tk.PhotoImage:
        key = ("badge", name, self.px(ICON))
        if key not in self._icon_cache:
            size = self.px(ICON)
            png = gfx.rounded_rect_png(size, size, size * 0.28, gfx.hex_to_rgb(gfx.badge_color(name)), None)
            self._icon_cache[key] = self._photo(png)
        return self._icon_cache[key]  # type: ignore[return-value]

    # ------------------------------------------------------------------ layout
    def _compute_layout(self) -> None:
        if self.view == "icons":
            avail, gap = self.view_w - 2 * self.px(PAD), self.px(TILE_GAP_X)
            fit = max(1, (avail + gap) // (self.px(TILE_W) + gap))
            max_in_section = max((len(idxs) for _, idxs in self._sections()), default=1)
            # Keep standard multi-column grid width consistent across sections
            self.cols = max(1, fit if len(self.apps) >= fit or any(a.group for a in self.apps) else max(1, min(fit, max_in_section)))
            self.card_w = max(self.px(TILE_W), (avail - (self.cols - 1) * gap) // self.cols)
        else:
            avail, gap = self.view_w - 2 * self.px(PAD), self.px(GAP)
            fit = max(1, (avail + gap) // (self.px(MIN_CARD) + gap))
            self.cols = max(1, min(fit, len(self.apps) or 1))
            self.card_w = (avail - (self.cols - 1) * gap) // self.cols

    def _lines(self) -> int:
        return max(1, -(-max(len(self.apps), 1) // self.cols))

    def _content_height(self) -> int:
        if self.view == "icons":
            if self._content_h > 0:
                return self._content_h
            sections = self._sections()
            if not sections:
                return 2 * self.px(PAD) + self.px(TILE_H)
            y = self.px(PAD)
            for s_idx, (header, indices) in enumerate(sections):
                if header is not None:
                    if s_idx > 0:
                        y += self.px(SECTION_GAP_TOP)
                    y += self.px(SECTION_H) + self.px(SECTION_GAP_BOTTOM)
                n_lines = max(1, -(-len(indices) // max(1, self.cols)))
                y += n_lines * self.px(TILE_H) + (n_lines - 1) * self.px(TILE_GAP_Y)
            return y + self.px(8)
        n = self._lines()
        return self.px(PAD) + n * self.px(ROW_H) + (n - 1) * self.px(GAP)

    def _max_list_height(self) -> int:
        screen = self.root.winfo_screenheight()
        unit = TILE_H if self.view == "icons" else ROW_H
        return max(self.px(unit) * 3, int(screen * 0.80) - self.px(BAR_PAD + BTN_H + STATUS_H + 40))

    def _width_for(self, cols: int) -> int:
        if self.view == "icons":
            gap, pad = self.px(TILE_GAP_X), 2 * self.px(PAD)
            width = pad + cols * self.px(TILE_W + 6) + (cols - 1) * gap
            screen = self.root.winfo_screenwidth() - self.px(40)
            return max(self.px(MIN_W_ICONS), min(width, screen))
        gap, pad = self.px(GAP), 2 * self.px(PAD)
        width = pad + cols * self.px(W - 2 * PAD) + (cols - 1) * gap
        screen = self.root.winfo_screenwidth() - self.px(40)
        if width > screen:
            width = max(pad + cols * self.px(MIN_CARD) + (cols - 1) * gap, self.px(W))
        return min(width, max(screen, self.px(W)))

    def set_columns(self, cols: int) -> None:
        cols = len(self.apps) if cols <= 0 else cols
        self.view_w = self._width_for(max(1, cols))
        self._fit_height = True
        self._relayout()
        self._resize()
        self._save_layout()

    def set_view(self, view: str) -> None:
        if view not in ("icons", "cards") or view == self.view:
            return
        self.disarm(repaint=False)
        self.view = view
        self._forced_view = None
        self._apply_minsize()
        self.apps, self.hidden_apps = self._partition_apps(self.all_apps)
        self.states = [None] * len(self.apps)
        self.cursor = None
        self.hover = self.pressed = None
        self.view_w = self.px(W_ICONS if view == "icons" else W)
        self._fit_height = True
        self._build_images()
        self._draw_rows()
        self._draw_bar()
        self._resize()
        self._save_layout()
        self.refresh_running()
        self.show_hint()

    def _relayout(self) -> None:
        old = (self.view, self.cols, self.card_w)
        self._compute_layout()
        target_key = (self.view, self.card_w, self.view_w, len(self.hidden_apps) > 0)
        if target_key != getattr(self, "_images_for", None):
            self._build_images()
        if (self.view, self.cols, self.card_w) != old or not self.rows:
            self._draw_rows()
        else:
            self.list.configure(scrollregion=(0, 0, self.view_w, self._content_height()))
        self._draw_bar()
        self.show_hint()

    def _on_configure(self, event) -> None:
        if event.widget is not self.root or self._closed:
            return
        size = (event.width, event.height)
        if self._set_size is None:
            return
        if abs(size[0] - self._set_size[0]) <= 2 and abs(size[1] - self._set_size[1]) <= 2:
            return
        if abs(size[1] - self._set_size[1]) > 2:
            self._fit_height = False
        self._set_size = size
        self._cancel(self._resize_after)
        self._resize_after = self._later(RESIZE_MS, self._after_user_resize)

    def _after_user_resize(self) -> None:
        self._resize_after = None
        width = self.root.winfo_width()
        min_w = self.px(MIN_W_ICONS if self.view == "icons" else W)
        if width != self.view_w:
            self.view_w = max(min_w, width)
            self._relayout()
            if self._fit_height:
                self._resize()
        self._save_layout()

    def _save_layout(self) -> None:
        default_w = W_ICONS if self.view == "icons" else W
        layout: dict = {"width": round(self.view_w / self.s)}
        if not self._fit_height:
            layout["height"] = round(self.root.winfo_height() / self.s)
        if self.view != "icons" or "view" in self._layout:
            layout["view"] = self.view
        if layout.get("width") == default_w and "height" not in layout and layout.get("view", "icons") == "icons" and "view" not in self._layout:
            layout = {}
        if layout == self._layout:
            return
        try:
            config.set_top_level(self.apps_path, "layout", layout or None)
            self._layout = layout
            self._file_stamp = self._stamp()
        except (OSError, ValueError) as exc:
            log.warning("could not save the layout: %s", exc)

    # ------------------------------------------------------------------ drawing
    def _draw_rows(self) -> None:
        if self.view == "icons":
            self._draw_icons()
        else:
            self._draw_cards()

    def _draw_icons(self) -> None:
        c, p, px = self.list, self.pal, self.px
        c.delete("all")
        self._drawn = True
        c.configure(bg=p.window)
        self._compute_layout()
        target_key = (self.view, self.card_w, self.view_w, len(self.hidden_apps) > 0)
        if target_key != getattr(self, "_images_for", None):
            self._build_images()

        tw, th = self.card_w, px(TILE_H)
        sq_sz = px(SQUIRCLE)
        gap_x, gap_y = px(TILE_GAP_X), px(TILE_GAP_Y)
        self.rows = [_Row(y=0) for _ in self.apps]

        if not self.apps:
            empty_msg = ("All apps are in the Drawer — click Drawer below to restore."
                         if self.hidden_apps else "No apps yet — click + Add app or Edit list.")
            c.create_text(self.view_w // 2, px(PAD) + th // 2, text=empty_msg,
                          fill=p.muted, font=self.f_status)
            self._content_h = 2 * px(PAD) + th
        else:
            y = px(PAD)
            sections = self._sections()
            for s_idx, (header, indices) in enumerate(sections):
                if header is not None:
                    if s_idx > 0:
                        y += px(SECTION_GAP_TOP)
                    sh = px(SECTION_H)
                    label_txt = header.upper()
                    tid = c.create_text(px(PAD) + px(2), y + sh // 2, anchor="w", text=label_txt,
                                        fill=p.section_text, font=self.f_section)
                    bbox = c.bbox(tid)
                    line_x0 = (bbox[2] + px(10)) if bbox else (px(PAD) + px(90))
                    line_x1 = self.view_w - px(PAD)
                    if line_x1 > line_x0 + px(12):
                        c.create_line(line_x0, y + sh // 2, line_x1, y + sh // 2, fill=p.section_line, width=1)
                    y += sh + px(SECTION_GAP_BOTTOM)

                for pos, app_idx in enumerate(indices):
                    app = self.apps[app_idx]
                    line, col = divmod(pos, self.cols)
                    x0 = px(PAD) + col * (tw + gap_x)
                    y0 = y + line * (th + gap_y)
                    sx = x0 + (tw - sq_sz) // 2
                    sy = y0 + px(6)

                    row = _Row(y=y0, x=x0, w=tw, h=th, sx=sx, sy=sy)
                    row.bg = c.create_image(sx, sy, anchor="nw", image=self._images["sq"])

                    art = self._tile_art_image(app)
                    c.create_image(sx + sq_sz // 2, sy + sq_sz // 2, anchor="center", image=art)

                    row.has_menu = bool(getattr(app, "menu", ()))
                    if row.has_menu:
                        mx, my = sx - px(2), sy - px(2)
                        row.menu_img = c.create_image(mx, my, anchor="nw", image=self._images["menu_badge"])
                        row.menu_txt = c.create_text(
                            mx + px(MENU_BADGE_W) // 2, my + px(MENU_BADGE_H) // 2 - 1,
                            text="▾", fill=p.text, font=self.f_key,
                        )

                    row.detectable = procs.matcher_for(app) is not None
                    dot_x = sx + sq_sz - px(TILE_DOT) + px(3)
                    dot_y = sy - px(3)
                    row.dot_x = dot_x
                    row.dot = c.create_image(dot_x, dot_y, anchor="nw", image=self._images["tile_dot"], state="hidden")

                    # Zero-shift Stop overlay centered along bottom of squircle
                    row.stop_img = c.create_image(sx + sq_sz // 2, sy + sq_sz - px(10), anchor="center",
                                                  image=self._images["tile_stop"], state="hidden")
                    row.stop_txt = c.create_text(sx + sq_sz // 2, sy + sq_sz - px(10), text="Stop",
                                                 fill=p.text, font=self.f_stop, justify="center", state="hidden")

                    label = self._fit_tile_label(app.display_name, tw - px(6))
                    row.label_id = c.create_text(
                        x0 + tw // 2, sy + sq_sz + px(6), anchor="n",
                        text=label, fill=p.text, font=self.f_tile, justify="center",
                    )
                    row.sub = c.create_text(0, 0, anchor="nw", text="", fill=p.muted, font=self.f_sub, state="hidden")
                    row.sub_w = tw
                    self.rows[app_idx] = row

                n_lines = max(1, -(-len(indices) // self.cols))
                y += n_lines * th + (n_lines - 1) * gap_y
            self._content_h = y + px(8)

        total = self._content_height()
        view = min(total, self._max_list_height())
        c.configure(width=self.view_w, height=view, scrollregion=(0, 0, self.view_w, total),
                    yscrollincrement=px(24))
        self._apply_states()

    def _draw_cards(self) -> None:
        c, p, px = self.list, self.pal, self.px
        c.delete("all")
        self.rows = []
        self._content_h = 0
        self._drawn = True
        c.configure(bg=p.window)
        self._compute_layout()
        target_key = (self.view, self.card_w, self.view_w, len(self.hidden_apps) > 0)
        if target_key != getattr(self, "_images_for", None):
            self._build_images()
        rw, rh = self.card_w, px(ROW_H)

        if not self.apps:
            c.create_text(self.view_w // 2, px(PAD) + rh // 2, text="No apps yet - click Edit list.",
                          fill=p.muted, font=self.f_status)
        for i, app in enumerate(self.apps):
            line, col = divmod(i, self.cols)
            x0 = px(PAD) + col * (rw + px(GAP))
            y = px(PAD) + line * (rh + px(GAP))
            row = _Row(y=y, x=x0, w=rw, h=rh)
            row.bg = c.create_image(x0, y, anchor="nw", image=self._images["row"])
            icon_x, icon_y = x0 + px(12), y + (rh - px(ICON)) // 2
            explicit_motif = icons.parse_glyph_spec(app.icon)
            if explicit_motif is not None:
                glyph_img = self._photo(icons.render_glyph_png(explicit_motif, px(ICON), app.display_name))
                self._keep.append(glyph_img)
                c.create_image(icon_x, icon_y, anchor="nw", image=self._badge_image(app.name))
                c.create_image(icon_x, icon_y, anchor="nw", image=glyph_img)
            else:
                image = self._icon_image(app)
                if image is not None:
                    c.create_image(icon_x, icon_y, anchor="nw", image=image)
                else:
                    c.create_image(icon_x, icon_y, anchor="nw", image=self._badge_image(app.name))
                    c.create_text(icon_x + px(ICON) // 2, icon_y + px(ICON) // 2, text=gfx.badge_letter(app.name),
                                  fill="#ffffff", font=self.f_badge)

            has_key = i < 9
            right = x0 + rw - px(12)
            if has_key:
                kx = right - px(KEYCAP)
                c.create_image(kx, y + (rh - px(KEYCAP)) // 2, anchor="nw", image=self._images["keycap"])
                c.create_text(kx + px(KEYCAP) // 2, y + rh // 2, text=str(i + 1), fill=p.muted, font=self.f_key)
                right = kx - px(10)
            row.detectable = procs.matcher_for(app) is not None
            row.stop_right = right
            row.dot_x = right - px(STOP_W) - px(10) - px(DOT)
            row.dot = c.create_image(row.dot_x, y + (rh - px(DOT)) // 2, anchor="nw",
                                     image=self._images["dot"], state="hidden")
            row.stop_img = c.create_image(right - px(STOP_W), y + (rh - px(STOP_H)) // 2, anchor="nw",
                                          image=self._images["stop"], state="hidden")
            row.stop_txt = c.create_text(right - px(STOP_W) // 2, y + rh // 2, text="Stop", fill=p.muted,
                                         font=self.f_stop, justify="center", state="hidden")
            text_x = icon_x + px(ICON) + px(12)
            max_w = (row.dot_x if row.detectable else right) - px(10) - text_x
            c.create_text(text_x, y + int(rh * 0.36), anchor="w", text=self._fit(app.name, self.f_name, max_w),
                          fill=p.text, font=self.f_name)
            row.sub = c.create_text(text_x, y + int(rh * 0.69), anchor="w", text="", fill=p.muted, font=self.f_sub)
            row.sub_w = max_w
            self.rows.append(row)

        total = self._content_height()
        view = min(total, self._max_list_height())
        c.configure(width=self.view_w, height=view, scrollregion=(0, 0, self.view_w, total),
                    yscrollincrement=px(24))
        self._apply_states()

    def _subtitle(self, i: int) -> tuple[str, str]:
        app, state = self.apps[i], self.states[i] if i < len(self.states) else None
        if state is True:
            return "Running", self.pal.running
        if state is False:
            return "Not running", self.pal.muted
        cmd = app.command.lower()
        if cmd.startswith(("http://", "https://")) or cmd.endswith((".html", ".htm")):
            return "Opens in your browser", self.pal.muted
        try:
            if commands.build_plan(app, check=False).is_open:
                return "Opens with its default app", self.pal.muted
        except LaunchError:
            pass
        return "Click to start", self.pal.muted

    def _apply_states(self) -> None:
        for i, row in enumerate(self.rows):
            text, colour = self._subtitle(i)
            self.list.itemconfigure(row.sub, text=self._fit(text, self.f_sub, row.sub_w), fill=colour)
            self._paint_row(i)
            self._paint_stop(i)
            self._paint_menu_badge(i)
        if self.armed is not None and not self._can_stop(self.armed):
            self.disarm()

    def _tile_hovered(self, i: int) -> bool:
        return bool(self.hover and len(self.hover) >= 2 and self.hover[0] in ("row", "stop", "menu") and self.hover[1] == i)

    def _paint_row(self, i: int) -> None:
        if i >= len(self.rows):
            return
        if self.view == "icons":
            pressed = self.pressed == ("row", i)
            hover = self._tile_hovered(i)
            focus = self.cursor == i
            running = i < len(self.states) and self.states[i] is True
            if pressed:
                key = "sq_pressed"
            elif focus and hover:
                key = "sq_focus_hover"
            elif focus:
                key = "sq_focus"
            elif running and hover:
                key = "sq_running_hover"
            elif running:
                key = "sq_running"
            elif hover:
                key = "sq_hover"
            else:
                key = "sq"
            self.list.itemconfigure(self.rows[i].bg, image=self._images[key])
            return

        pressed, hover = self.pressed == ("row", i), self.hover == ("row", i)
        focus = self.cursor == i
        if pressed:
            key = "row_pressed"
        elif focus and hover:
            key = "row_focus_hover"
        elif focus:
            key = "row_focus"
        elif hover:
            key = "row_hover"
        else:
            key = "row"
        self.list.itemconfigure(self.rows[i].bg, image=self._images[key])

    def _paint_menu_badge(self, i: int) -> None:
        if i >= len(self.rows) or self.view != "icons":
            return
        row = self.rows[i]
        if not row.has_menu or not row.menu_img:
            return
        active = self.hover == ("menu", i) or self.pressed == ("menu", i)
        self.list.itemconfigure(row.menu_img, image=self._images["menu_badge_hover" if active else "menu_badge"])
        self.list.itemconfigure(row.menu_txt, fill=self.pal.accent if active else self.pal.text)

    # ------------------------------------------------------------------ the Stop pill
    def _can_stop(self, i: int) -> bool:
        return 0 <= i < len(self.apps) and i < len(self.states) and self.states[i] is True

    def _stop_mode(self, i: int) -> str:
        if self.apps[i] in self._stopping:
            return "stopping"
        if self.armed == i and self._armed_app == self.apps[i]:
            return "armed"
        return "idle"

    def _menu_box(self, i: int) -> tuple[int, int, int, int]:
        row = self.rows[i]
        mx, my = row.sx - self.px(2), row.sy - self.px(2)
        return mx, my, mx + self.px(MENU_BADGE_W), my + self.px(MENU_BADGE_H)

    def _stop_box(self, i: int) -> tuple[int, int, int, int]:
        row = self.rows[i]
        mode = self._stop_mode(i)
        if self.view == "icons":
            w, h = self._tile_stop_size[mode]
            cx = row.sx + self.px(SQUIRCLE) // 2
            cy = row.sy + self.px(SQUIRCLE) - self.px(10)
            return cx - w // 2, cy - h // 2, cx + (w - w // 2), cy + (h - h // 2)
        w, h = self._stop_size[mode]
        y0 = row.y + (self.px(ROW_H) - h) // 2
        return row.stop_right - w, y0, row.stop_right, y0 + h

    def _stop_visible_in_icons(self, i: int) -> bool:
        if not self._can_stop(i):
            return False
        mode = self._stop_mode(i)
        if mode in ("armed", "stopping"):
            return True
        return self._tile_hovered(i)

    def _paint_stop(self, i: int) -> None:
        if i >= len(self.rows):
            return
        row, c, p = self.rows[i], self.list, self.pal
        if not self._can_stop(i):
            for item in (row.stop_img, row.stop_txt, row.dot):
                c.itemconfigure(item, state="hidden")
            return
        mode = self._stop_mode(i)
        tag = "_pressed" if self.pressed == ("stop", i) else "_hover" if self.hover == ("stop", i) else ""

        if self.view == "icons":
            c.itemconfigure(row.dot, state="normal" if mode != "armed" else "hidden")
            if not self._stop_visible_in_icons(i):
                c.itemconfigure(row.stop_img, state="hidden")
                c.itemconfigure(row.stop_txt, state="hidden")
                return
            if mode == "idle":
                key, label, colour = "tile_stop" + tag, "Stop", (p.danger if tag else p.text)
            elif mode == "armed":
                key, label, colour = "tile_armed" + tag, "Confirm", p.on_danger
            else:
                key, label, colour = "tile_stopping", "Stopping…", p.muted
            x0, y0, x1, y1 = self._stop_box(i)
            cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
            c.coords(row.stop_img, cx, cy)
            c.itemconfigure(row.stop_img, image=self._images[key], state="normal")
            c.coords(row.stop_txt, cx, cy)
            c.itemconfigure(row.stop_txt, text=label, fill=colour, state="normal")
            return

        if mode == "idle":
            key, label, colour = "stop" + tag, "Stop", (p.danger if tag else p.muted)
        elif mode == "armed":
            key, label, colour = "armed" + tag, "Click again\nto stop", p.on_danger
        else:
            key, label, colour = "stopping", "Stopping…", p.muted
        x0, y0, x1, y1 = self._stop_box(i)
        c.coords(row.stop_img, x0, y0)
        c.itemconfigure(row.stop_img, image=self._images[key], state="normal")
        c.coords(row.stop_txt, (x0 + x1) // 2, (y0 + y1) // 2)
        c.itemconfigure(row.stop_txt, text=label, fill=colour, state="normal")
        c.itemconfigure(row.dot, state="normal" if mode == "idle" else "hidden")

    # ------------------------------------------------------------------ drawing the bar
    def _draw_bar(self) -> None:
        c, p, px = self.bar, self.pal, self.px
        c.delete("all")
        c.configure(bg=p.window)
        target_key = (self.view, self.card_w, self.view_w, len(self.hidden_apps) > 0)
        if target_key != getattr(self, "_images_for", None):
            self._build_images()
        x0, y0 = px(PAD), px(BAR_PAD)
        bh = px(BTN_H)
        add_w, edit_w, drawer_w = self._btn_w["add"], self._btn_w["edit"], self._btn_w.get("drawer", 0)
        self._btn_rects = {
            "add": (x0, y0, x0 + add_w, y0 + bh),
            "edit": (x0 + add_w + px(8), y0, x0 + add_w + px(8) + edit_w, y0 + bh),
        }
        specs = [("add", "+  Add app", p.on_accent, self.f_btn), ("edit", "Edit list", p.text, self.f_btn)]
        if drawer_w > 0 and self.hidden_apps:
            dx1 = self.view_w - px(PAD)
            dx0 = dx1 - drawer_w
            self._btn_rects["drawer"] = (dx0, y0, dx1, y0 + bh)
            specs.append(("drawer", f"Drawer ({len(self.hidden_apps)})", p.muted, self.f_btn_sm))

        self._btn_items: dict[str, int] = {}
        for name, label, colour, font in specs:
            bx0, by0, bx1, by1 = self._btn_rects[name]
            self._btn_items[name] = c.create_image(bx0, by0, anchor="nw", image=self._images[name])
            c.create_text((bx0 + bx1) // 2, (by0 + by1) // 2, text=label, fill=colour, font=font)
        self.status_id = c.create_text(x0, y0 + bh + px(10), anchor="nw", width=self.view_w - 2 * px(PAD),
                                       text="", font=self.f_status, fill=p.muted)
        c.configure(width=self.view_w, height=y0 + bh + px(10) + px(STATUS_H) - px(6))

    def _paint_button(self, name: str) -> None:
        if name not in self._btn_items:
            return
        if self.pressed == (name,):
            key = f"{name}_pressed"
        elif self.hover == (name,):
            key = f"{name}_hover"
        else:
            key = name
        self.bar.itemconfigure(self._btn_items[name], image=self._images[key])

    # ------------------------------------------------------------------ window size / chrome
    def _resize(self, first: bool = False) -> None:
        self.root.update_idletasks()
        width = self.view_w
        bar_h = self.bar.winfo_reqheight()
        unit_h = TILE_H if self.view == "icons" else ROW_H
        if self._fit_height:
            height = min(self._content_height(), self._max_list_height()) + bar_h
        elif first:
            height = max(self.px(self._layout.get("height", 0)), self.px(unit_h + PAD) + bar_h)
        else:
            height = self.root.winfo_height()
        self._set_size = (width, height)
        if first:
            sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
            self.root.geometry(f"{width}x{height}+{max(0, (sw - width) // 2)}+{max(0, (sh - height) // 3)}")
        else:
            self.root.geometry(f"{width}x{height}")
        self._apply_chrome()

    def _apply_chrome(self) -> None:
        try:
            hwnd = winutil.toplevel_hwnd(self.root)
            winutil.set_dark_title_bar(hwnd, self.pal.dark)
            if self.ico_path:
                winutil.set_window_icons(hwnd, self.ico_path)
        except Exception:
            log.exception("window chrome")

    # ------------------------------------------------------------------ status line
    def show_status(self, text: str, kind: str = "ok", ms: Optional[int] = None) -> None:
        colour = {"error": self.pal.error, "ok": self.pal.text}.get(kind, self.pal.muted)
        self.bar.itemconfigure(self.status_id, text=self._clip(text), fill=colour)
        self._cancel(self._status_after)
        self._status_after = None
        if ms is None:
            ms = HINT_DELAY_ERR if kind == "error" else HINT_DELAY_OK
        if ms > 0:
            self._status_after = self._later(ms, self.show_hint)

    def _hover_hint_text(self) -> Optional[str]:
        if self.view != "icons" or not self.hover or len(self.hover) < 2:
            return None
        if self.hover[0] not in ("row", "stop", "menu"):
            return None
        idx = self.hover[1]
        if not 0 <= idx < len(self.apps):
            return None
        app = self.apps[idx]
        parts = [app.name]
        if idx < len(self.states) and self.states[idx] is True:
            parts.append("Running")
        if getattr(app, "menu", ()):
            parts.append(f"{len(app.menu)} menu items (▾)")
        return "   ·   ".join(parts)

    def show_hint(self) -> None:
        self._status_after = None
        hover_text = self._hover_hint_text()
        text, kind = self.file_message
        if not text and hover_text:
            self.bar.itemconfigure(self.status_id, text=self._clip(hover_text), fill=self.pal.text)
            return
        if not text:
            n = min(len(self.apps), 9)
            keys = ("1" if n == 1 else f"1–{n}") if n else ""
            text = ((f"{keys} launch   ·   Shift+{keys} stop   ·   " if keys else "")
                    + "Right-click: more")
            kind = "hint"
        self.bar.itemconfigure(self.status_id, text=self._clip(text),
                               fill=self.pal.error if kind == "error" else self.pal.muted)

    def _clip(self, text: str) -> str:
        limit = 2 * int((self.view_w - 2 * self.px(PAD)) / max(1, self.f_status.measure("n")) * 1.15)
        return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"

    # ------------------------------------------------------------------ loading apps.json
    def _stamp(self) -> Optional[tuple]:
        try:
            st = self.apps_path.stat()
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    def reload(self, force: bool = False) -> bool:
        stamp = self._stamp()
        if not force and stamp == self._file_stamp:
            return False
        self._file_stamp = stamp
        result = config.load_apps(self.apps_path)
        if not result.ok:
            self.file_message = (result.message + (" - showing the previous list." if self.apps else ""), "error")
            log.warning("apps.json not loaded: %s", result.message)
            self._refresh_hint_if_idle()
            return False
        problems = result.errors + result.warnings
        self.file_message = ((problems[0] + (f" (+{len(problems) - 1} more)" if len(problems) > 1 else "")),
                             "error" if result.errors else "hint") if problems else ("", "hint")
        for problem in problems:
            log.warning("apps.json: %s", problem)

        if self._forced_view is None and "view" in result.layout and result.layout["view"] in ("icons", "cards"):
            if result.layout["view"] != self.view:
                self.view = result.layout["view"]
                self._apply_minsize()

        visible, hidden = self._partition_apps(result.apps)
        changed = (visible != self.apps) or (hidden != self.hidden_apps)
        self.all_apps = list(result.apps)
        self.apps = visible
        self.hidden_apps = hidden
        usage.ensure_seen(self.apps_path, [a.name for a in self.all_apps])

        if result.theme != self._file_theme:
            self._file_theme = result.theme
            self._check_theme()
        if changed or force:
            self.disarm(repaint=False)
            self.states = [None] * len(self.apps)
            self.cursor = None if self.cursor is None or self.cursor >= len(self.apps) else self.cursor
            self.hover = self.pressed = None
            self._draw_rows()
            if not force:
                self._draw_bar()
                self._resize()
                self.refresh_running()
            self._refresh_drawer_window()
        self._refresh_hint_if_idle()
        return changed

    def _refresh_hint_if_idle(self) -> None:
        if self._status_after is None and hasattr(self, "status_id"):
            self.show_hint()

    def _file_tick(self) -> None:
        try:
            self._check_theme()
            self.reload()
        except Exception:
            log.exception("file tick")
        self._later(FILE_EVERY_MS, self._file_tick)

    def _check_theme(self) -> None:
        dark = self._is_dark()
        if dark != self.pal.dark:
            self.set_theme(dark)

    def set_theme(self, dark: bool) -> None:
        self.pal = palette_for(dark)
        self.root.configure(bg=self.pal.window)
        self._build_images()
        self._draw_rows()
        self._draw_bar()
        self._resize()
        self.show_hint()
        self._refresh_drawer_window()

    # ------------------------------------------------------------------ running detection
    def _running_tick(self) -> None:
        try:
            if self.root.state() != "iconic":
                self.refresh_running()
        except Exception:
            log.exception("running tick")
        self._later(RUNNING_EVERY_MS, self._running_tick)

    def refresh_running(self) -> None:
        if self._scanning or self._closed:
            return
        if not self.threaded:
            self._apply_scan(self._safe_scan())
            return
        self._scanning = True
        self._scan_result = None

        def work() -> None:
            self._scan_result = (self._safe_scan(),)

        threading.Thread(target=work, name="scan", daemon=True).start()
        self._later(40, self._poll_scan)

    def _safe_scan(self):
        try:
            return self.scan()
        except Exception:
            log.exception("process scan")
            return None

    def _poll_scan(self) -> None:
        if self._scan_result is None:
            self._later(40, self._poll_scan)
            return
        (found,) = self._scan_result
        self._scanning = False
        self._apply_scan(found)

    def _apply_scan(self, found) -> None:
        states = procs.running_states(self.apps, found, ignore_pid=os.getpid())
        if states != self.states:
            self.states = states
            self._apply_states()

    def _after_launch(self) -> None:
        for ms in (1500, 4500):
            self._later(ms, self.refresh_running)

    # ------------------------------------------------------------------ actions
    def _raw_index_of(self, name: str) -> int:
        for idx, entry in enumerate(self.all_apps):
            if entry.name == name:
                return idx
        return -1

    def launch_index(self, i: int) -> None:
        if not 0 <= i < len(self.apps):
            return
        self.disarm()
        app = self.apps[i]
        self._do_launch(app, usage_name=app.name)

    def launch_menu_item(self, i: int, item: "config.MenuItem") -> None:
        if not 0 <= i < len(self.apps):
            return
        self.disarm()
        parent = self.apps[i]
        sub_app = item.to_app(parent)
        self._do_launch(sub_app, usage_name=parent.name)

    def launch_hidden(self, app: App) -> None:
        self.disarm()
        self._do_launch(app, usage_name=app.name)

    def _do_launch(self, app: App, *, usage_name: str) -> None:
        try:
            self.launch_fn(app)
        except LaunchError as exc:
            log.warning("launch %s failed: %s", app.name, exc)
            self.show_status(f"Could not start {app.name}: {exc}", "error")
        except Exception as exc:
            log.exception("launch %s", app.name)
            self.show_status(f"Could not start {app.name}: {type(exc).__name__}: {exc}", "error")
        else:
            usage.record_open(self.apps_path, usage_name)
            log.info("launched %s", app.name)
            self.show_status(f"Started {app.name}", "ok")
            self._after_launch()

    def move_to_drawer(self, i: int) -> bool:
        if not 0 <= i < len(self.apps):
            return False
        self.disarm()
        app = self.apps[i]
        try:
            config.set_hidden(self.apps_path, app.name, True, index=self._raw_index_of(app.name))
        except (OSError, ValueError) as exc:
            self.show_status(f"Could not move {app.name} to Drawer: {exc}", "error")
            return False
        self.reload()
        self.show_status(f"Moved {app.name} to Drawer ({len(self.hidden_apps)} hidden)", "ok")
        return True

    def restore_from_drawer(self, name: str) -> bool:
        self.disarm()
        try:
            config.set_hidden(self.apps_path, name, False, index=self._raw_index_of(name))
        except (OSError, ValueError) as exc:
            self.show_status(f"Could not restore {name}: {exc}", "error")
            return False
        self.reload()
        self.show_status(f"Restored {name} to grid", "ok")
        return True

    def open_drawer(self) -> None:
        if not self.hidden_apps:
            if self._drawer_win is not None:
                try:
                    self._drawer_win.destroy()
                except tk.TclError:
                    pass
                self._drawer_win = None
            return
        if self._drawer_win is not None and self._drawer_win.winfo_exists():
            self._drawer_win.lift()
            self._drawer_win.focus_force()
            return

        p, px = self.pal, self.px
        win = tk.Toplevel(self.root)
        win.withdraw()
        win.title(f"Drawer ({len(self.hidden_apps)} hidden)")
        win.configure(bg=p.window)
        win.resizable(False, False)
        win.transient(self.root)
        self._drawer_win = win

        def on_close() -> None:
            self._drawer_win = None
            try:
                win.destroy()
            except tk.TclError:
                pass

        win.protocol("WM_DELETE_WINDOW", on_close)
        win.bind("<Escape>", lambda e: on_close())
        self._populate_drawer(win)
        win.update_idletasks()
        w, h = max(px(360), win.winfo_reqwidth()), win.winfo_reqheight()
        rx = self.root.winfo_rootx() + max(0, (self.root.winfo_width() - w) // 2)
        ry = self.root.winfo_rooty() + max(px(32), self.root.winfo_height() - h - px(64))
        sw, sh = win.winfo_screenwidth(), win.winfo_screenheight()
        win.geometry(f"{w}x{h}+{max(0, min(rx, sw - w))}+{max(0, min(ry, sh - h - 40))}")
        win.deiconify()
        try:
            winutil.set_dark_title_bar(winutil.toplevel_hwnd(win), p.dark)
        except Exception:
            pass

    def _populate_drawer(self, win: tk.Toplevel) -> None:
        for child in win.winfo_children():
            child.destroy()
        p, px = self.pal, self.px
        win.configure(bg=p.window)
        win.title(f"Drawer ({len(self.hidden_apps)} hidden)")

        outer = tk.Frame(win, bg=p.window, padx=px(14), pady=px(12))
        outer.pack(fill="both", expand=True)

        tk.Label(
            outer, text="Hidden apps (kept out of the main grid)",
            bg=p.window, fg=p.muted, font=self.f_status, anchor="w",
        ).pack(fill="x", pady=(0, px(8)))

        for h_app in self.hidden_apps:
            row_f = tk.Frame(outer, bg=p.card, padx=px(10), pady=px(6), highlightthickness=1,
                             highlightbackground=p.card_border)
            row_f.pack(fill="x", pady=(0, px(6)))
            tk.Label(row_f, text=h_app.name, bg=p.card, fg=p.text, font=self.f_tile, anchor="w").pack(
                side="left", fill="x", expand=True
            )
            tk.Button(
                row_f, text="Restore to Grid",
                command=lambda n=h_app.name: self.restore_from_drawer(n),
                bg=p.accent, fg=p.on_accent, activebackground=p.accent_hover, activeforeground=p.on_accent,
                relief="flat", bd=0, font=self.f_stop, padx=px(10), pady=px(3), cursor="hand2",
            ).pack(side="right", padx=(px(6), 0))
            tk.Button(
                row_f, text="Open",
                command=lambda a=h_app: self.launch_hidden(a),
                bg=p.secondary, fg=p.text, activebackground=p.secondary_hover, activeforeground=p.text,
                relief="flat", bd=0, font=self.f_stop, padx=px(10), pady=px(3), cursor="hand2",
                highlightthickness=1, highlightbackground=p.card_border,
            ).pack(side="right")

    def _refresh_drawer_window(self) -> None:
        if self._drawer_win is None or not self._drawer_win.winfo_exists():
            self._drawer_win = None
            return
        if not self.hidden_apps:
            try:
                self._drawer_win.destroy()
            except tk.TclError:
                pass
            self._drawer_win = None
            return
        self._populate_drawer(self._drawer_win)

    def add_app(self) -> None:
        self.disarm()
        props.AppDialog(self.root, self.pal, self.s, app=None, on_save=self._save_new)

    def _save_new(self, fields: dict) -> str:
        if any(a.name == fields["name"] for a in self.all_apps):
            return f"There is already an app called {fields['name']} - pick another name."
        try:
            config.ensure_file(self.apps_path)
            config.add_entry(self.apps_path, fields)
        except (OSError, ValueError) as exc:
            return f"Could not save: {exc}"
        self.reload()
        self.show_status(f"Added {fields['name']}", "ok")
        return ""

    def show_properties(self, i: int, focus_options: bool = False) -> None:
        if not 0 <= i < len(self.apps):
            return
        self.disarm()
        app = self.apps[i]
        raw_idx = self._raw_index_of(app.name)

        def save(fields: dict) -> str:
            if fields["name"] != app.name and any(a.name == fields["name"] for a in self.all_apps):
                return f"There is already an app called {fields['name']} - pick another name."
            try:
                config.update_entry(self.apps_path, raw_idx, app.name, fields)
            except (OSError, ValueError) as exc:
                return f"Could not save: {exc}"
            self.reload()
            self.show_status(f"Saved {fields['name']}", "ok")
            return ""

        props.AppDialog(self.root, self.pal, self.s, app=app, on_save=save, focus_options=focus_options)

    def remove_app(self, i: int) -> None:
        if not 0 <= i < len(self.apps):
            return
        app = self.apps[i]
        if not messagebox.askyesno("Remove app", f"Take {app.name} off the list?\n\n"
                                   "Only the launcher entry goes; the app itself is not touched.",
                                   parent=self.root):
            return
        try:
            config.remove_entry(self.apps_path, self._raw_index_of(app.name), app.name)
        except (OSError, ValueError) as exc:
            self.show_status(f"Could not remove {app.name}: {exc}", "error")
            return
        self.reload()
        self.show_status(f"Removed {app.name}", "ok")

    def _menu(self) -> tk.Menu:
        p = self.pal
        return tk.Menu(self.root, tearoff=0, bg=p.card, fg=p.text, activebackground=p.accent,
                       activeforeground=p.on_accent, disabledforeground=p.muted, font=self.f_status)

    def _layout_menu(self, parent: tk.Menu) -> tk.Menu:
        menu = tk.Menu(parent, tearoff=0, bg=self.pal.card, fg=self.pal.text, activebackground=self.pal.accent,
                       activeforeground=self.pal.on_accent, font=self.f_status)
        icon_mark = "✓  " if self.view == "icons" else "     "
        card_mark = "✓  " if self.view == "cards" else "     "
        menu.add_command(label=f"{icon_mark}Icon grid", command=lambda: self.set_view("icons"))
        menu.add_command(label=f"{card_mark}Compact cards", command=lambda: self.set_view("cards"))
        menu.add_separator()
        if self.view == "icons":
            for label, cols in (("4 columns", 4), ("5 columns", 5), ("6 columns", 6), ("7 columns", 7)):
                menu.add_command(label=label, command=lambda c=cols: self.set_columns(c))
        else:
            for label, cols in (("One column", 1), ("Two columns", 2), ("Three columns", 3),
                                ("One row (horizontal)", 0)):
                menu.add_command(label=label, command=lambda c=cols: self.set_columns(c))
        menu.add_separator()
        menu.add_command(label="Or drag the window's edges: tiles fill the width", state="disabled")
        return menu

    def _populate_app_menu_items(self, menu: tk.Menu, i: int) -> None:
        app = self.apps[i]
        if getattr(app, "menu", ()):
            for item in app.menu:
                menu.add_command(label=item.name, command=lambda m=item: self.launch_menu_item(i, m))
            menu.add_separator()
        menu.add_command(label=f"Open {app.name}", command=lambda: self.launch_index(i))
        if self._can_stop(i):
            menu.add_command(label="Stop", command=lambda: self._menu_stop(i))
        menu.add_separator()
        menu.add_command(label="Move to Drawer", command=lambda: self.move_to_drawer(i))
        menu.add_command(label="Launch options…", command=lambda: self.show_properties(i, focus_options=True))
        menu.add_command(label="Properties…", command=lambda: self.show_properties(i))
        menu.add_command(label="Remove from list…", command=lambda: self.remove_app(i))

    def _open_sub_menu(self, i: int, x_root: int, y_root: int) -> None:
        if not 0 <= i < len(self.apps):
            return
        menu = self._menu()
        self._populate_app_menu_items(menu, i)
        try:
            menu.tk_popup(x_root, y_root)
        finally:
            menu.grab_release()

    def _on_right_click(self, event) -> None:
        hit = self._hit(event) if event.widget is self.list else None
        menu = self._menu()
        if hit and hit[0] in ("row", "stop", "menu"):
            self._populate_app_menu_items(menu, hit[1])
            menu.add_separator()
        menu.add_command(label="Add app…", command=self.add_app)
        if self.hidden_apps:
            menu.add_command(label=f"Drawer ({len(self.hidden_apps)})…", command=self.open_drawer)
        menu.add_cascade(label="Layout", menu=self._layout_menu(menu))
        menu.add_command(label="Edit list (apps.json)", command=self.edit_list)
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _menu_stop(self, i: int) -> None:
        if self._can_stop(i) and self.apps[i] not in self._stopping:
            self.disarm()
            self._begin_stop(i)

    def edit_list(self) -> None:
        config.ensure_file(self.apps_path)
        try:
            self.edit_fn(str(self.apps_path))
        except LaunchError as exc:
            self.show_status(f"Could not open {self.apps_path.name}: {exc}", "error")
        else:
            self.show_status(f"Opened {self.apps_path.name} - save it and the list updates.", "ok")

    # ------------------------------------------------------------------ stopping
    def arm(self, i: int, via_key: bool = False) -> None:
        self.disarm()
        self.armed, self._armed_app = i, self.apps[i]
        self._armed_after = self._later(ARM_MS, self.disarm)
        self._paint_stop(i)
        if via_key:
            self.show_status(f"Press Shift+{i + 1} again to stop {self.apps[i].name}", "hint", ARM_MS)

    def disarm(self, repaint: bool = True) -> None:
        self._cancel(self._armed_after)
        self._armed_after = None
        old, self.armed, self._armed_app = self.armed, None, None
        if repaint and old is not None and old < len(self.rows):
            self._paint_stop(old)

    def stop_clicked(self, i: int, via_key: bool = False) -> None:
        if not 0 <= i < len(self.apps):
            return
        app = self.apps[i]
        if app in self._stopping:
            return
        if not self._can_stop(i):
            if via_key:
                if self.rows and not self.rows[i].detectable:
                    self.show_status(f"{app.name} cannot be detected as running, so it cannot be stopped here",
                                     "hint")
                else:
                    self.show_status(f"{app.name} is not running", "hint")
            return
        if self.armed == i and self._armed_app == app:
            self.disarm()
            self._begin_stop(i)
        else:
            self.arm(i, via_key)

    def _begin_stop(self, i: int) -> None:
        app = self.apps[i]
        self._stopping.append(app)
        snapshot = list(self.apps)
        self._paint_stop(i)
        self.show_status(f"Stopping {app.name}…", "ok", 0)
        log.info("stopping %s", app.name)
        if not self.threaded:
            self._finish_stop(app, self._run_stop(app, snapshot))
            return

        def work() -> None:
            self._stop_results.append((app, self._run_stop(app, snapshot)))

        worker = threading.Thread(target=work, name=f"stop-{app.name}", daemon=True)
        self._stop_threads.append(worker)
        worker.start()
        self._later(100, self._poll_stops)

    def _run_stop(self, app: App, snapshot: list):
        try:
            return self.stop_fn(app, snapshot)
        except Exception as exc:
            log.exception("stop %s", app.name)
            return stopmod.StopResult(False, f"Could not stop {app.name}: {type(exc).__name__}: {exc}", "error")

    def _poll_stops(self) -> None:
        while self._stop_results:
            app, result = self._stop_results.pop(0)
            self._finish_stop(app, result)
        if self._stopping:
            self._later(100, self._poll_stops)

    def _finish_stop(self, app: App, result) -> None:
        if app in self._stopping:
            self._stopping.remove(app)
        log.info("stop %s: %s", app.name, result.message)
        self.show_status(result.message, "error" if result.level == "error" else "ok",
                         8000 if result.level == "warn" else None)
        try:
            index = self.apps.index(app)
        except ValueError:
            index = None
        if index is not None and result.ok and index < len(self.states):
            self.states[index] = False
        self._apply_states()
        self.refresh_running()
        self._after_launch()

    def close(self) -> None:
        if self._drawer_win is not None:
            try:
                self._drawer_win.destroy()
            except tk.TclError:
                pass
            self._drawer_win = None
        if self._drawn and self.root.winfo_viewable():
            self._save_layout()
        self._closed = True
        for after_id in list(self._timers):
            self._cancel(after_id)
        if any(t.is_alive() for t in self._stop_threads):
            try:
                self.root.withdraw()
            except tk.TclError:
                pass
            deadline = time.monotonic() + CLOSE_GRACE_S
            for worker in self._stop_threads:
                worker.join(max(0.0, deadline - time.monotonic()))
        try:
            self.root.destroy()
        except tk.TclError:
            pass

    # ------------------------------------------------------------------ input
    def _bind(self) -> None:
        r = self.root
        r.bind("<Key>", self._on_key)
        r.bind("<FocusIn>", self._on_focus_in)
        r.protocol("WM_DELETE_WINDOW", self.close)
        for canvas in (self.list, self.bar):
            canvas.bind("<Motion>", self._on_motion)
            canvas.bind("<Leave>", self._on_leave)
            canvas.bind("<ButtonPress-1>", self._on_press)
            canvas.bind("<ButtonRelease-1>", self._on_release)
        self.list.bind("<MouseWheel>", self._on_wheel)
        for canvas in (self.list, self.bar):
            canvas.bind("<ButtonPress-3>", self._on_right_click)
        r.bind("<Configure>", self._on_configure, add="+")

    def _on_focus_in(self, event) -> None:
        if event.widget is self.root:
            self.reload()
            self.refresh_running()

    def _on_wheel(self, event) -> None:
        if self._content_height() > int(self.list.cget("height")):
            self.list.yview_scroll(-1 if event.delta > 0 else 1, "units")

    def press_keys(self, keys: str) -> None:
        for ch in keys:
            self.handle_char(ch)

    def handle_char(self, ch: str) -> bool:
        if ch in "123456789" and ch != "":
            index = int(ch) - 1
            if index < len(self.apps):
                self.launch_index(index)
                return True
            return False
        return False

    def _on_key(self, event) -> None:
        if event.state & 0x4 or event.state & 0x20000:
            return
        sym = event.keysym
        code = getattr(event, "keycode", 0)
        if event.state & 0x1 and 49 <= code <= 57 and not (event.char or "").isdigit():
            self.stop_clicked(code - 49, via_key=True)
            return
        if sym == "Escape":
            self.close()
        elif sym in ("Left", "Right") and self.view == "icons":
            if not self.apps:
                return
            step = -1 if sym == "Left" else 1
            self._move_cursor(0 if self.cursor is None and step > 0 else
                              len(self.apps) - 1 if self.cursor is None else
                              (self.cursor + step) % len(self.apps))
        elif sym in ("Up", "Down"):
            if not self.apps:
                return
            if self.view == "icons" and self.cols > 1 and self.cursor is not None:
                cur = self.rows[self.cursor]
                cx = cur.x + cur.w // 2
                candidates = [
                    idx for idx, r in enumerate(self.rows)
                    if (r.y < cur.y if sym == "Up" else r.y > cur.y)
                ]
                if candidates:
                    target_y = max(self.rows[idx].y for idx in candidates) if sym == "Up" else min(self.rows[idx].y for idx in candidates)
                    same_row = [idx for idx in candidates if self.rows[idx].y == target_y]
                    best = min(same_row, key=lambda idx: abs((self.rows[idx].x + self.rows[idx].w // 2) - cx))
                    self._move_cursor(best)
                    return
            step = -1 if sym == "Up" else 1
            self._move_cursor(0 if self.cursor is None and step > 0 else
                              len(self.apps) - 1 if self.cursor is None else
                              (self.cursor + step) % len(self.apps))
        elif sym in ("Home", "End") and self.apps:
            self._move_cursor(0 if sym == "Home" else len(self.apps) - 1)
        elif sym in ("Return", "KP_Enter", "space") and self.cursor is not None:
            self.launch_index(self.cursor)
        elif event.char:
            self.handle_char(event.char)

    def _move_cursor(self, index: int) -> None:
        old, self.cursor = self.cursor, index
        if old is not None:
            self._paint_row(old)
        self._paint_row(index)
        self._scroll_to(index)

    def _scroll_to(self, index: int) -> None:
        total, view = self._content_height(), int(self.list.cget("height"))
        if total <= view or index >= len(self.rows):
            return
        top = self.rows[index].y - self.px(PAD)
        self.list.yview_moveto(max(0.0, min(1.0, top / total)))

    def _hit(self, event) -> Optional[tuple]:
        if event.widget is self.bar:
            for name, (x0, y0, x1, y1) in self._btn_rects.items():
                if x0 <= event.x < x1 and y0 <= event.y < y1:
                    return (name,)
            return None
        x, y = event.x, self.list.canvasy(event.y)
        for index, row in enumerate(self.rows):
            if row.x <= x < row.x + row.w and row.y <= y < row.y + row.h:
                if self.view == "icons" and row.has_menu:
                    mx0, my0, mx1, my1 = self._menu_box(index)
                    if mx0 <= x < mx1 and my0 <= y < my1:
                        return ("menu", index)
                if self._can_stop(index):
                    sx0, sy0, sx1, sy1 = self._stop_box(index)
                    if sx0 <= x < sx1 and sy0 <= y < sy1:
                        return ("stop", index)
                return ("row", index)
        return None

    def _set_hover(self, hit: Optional[tuple]) -> None:
        if hit == self.hover:
            return
        old, self.hover = self.hover, hit
        self._repaint(old)
        self._repaint(hit)
        self._refresh_hint_if_idle()

    def _repaint(self, target: Optional[tuple]) -> None:
        if not target:
            return
        if target[0] in ("row", "stop", "menu"):
            idx = target[1]
            self._paint_row(idx)
            self._paint_stop(idx)
            self._paint_menu_badge(idx)
        else:
            self._paint_button(target[0])

    def _on_motion(self, event) -> None:
        hit = self._hit(event)
        self._set_hover(hit)
        event.widget.configure(cursor="hand2" if hit else "")

    def _on_leave(self, event) -> None:
        self._set_hover(None)
        event.widget.configure(cursor="")

    def _on_press(self, event) -> None:
        hit = self._hit(event)
        self.pressed = hit
        self.cursor = None if hit and hit[0] in ("row", "menu") else self.cursor
        self._repaint(hit)

    def _on_release(self, event) -> None:
        pressed, self.pressed = self.pressed, None
        self._repaint(pressed)
        hit = self._hit(event)
        if not pressed or hit != pressed:
            return
        if pressed[0] == "row":
            self.launch_index(pressed[1])
        elif pressed[0] == "stop":
            self.stop_clicked(pressed[1])
        elif pressed[0] == "menu":
            idx = pressed[1]
            rx = getattr(event, "x_root", self.root.winfo_rootx() + self.rows[idx].sx)
            ry = getattr(event, "y_root", self.root.winfo_rooty() + self.rows[idx].sy + self.px(MENU_BADGE_H))
            self._open_sub_menu(idx, rx, ry)
        elif pressed[0] == "add":
            self.add_app()
        elif pressed[0] == "edit":
            self.edit_list()
        elif pressed[0] == "drawer":
            self.open_drawer()

    # ------------------------------------------------------------------ misc
    def _on_callback_error(self, exc, val, tb) -> None:
        self.callback_errors += 1
        log.error("UI callback failed", exc_info=(exc, val, tb))
        try:
            self.show_status(f"Something went wrong: {val}", "error")
        except Exception:
            pass

    def snapshot(self, path: Path | str) -> bool:
        self.root.update()
        shot = winutil.capture_window_bgra(winutil.toplevel_hwnd(self.root))
        if not shot:
            return False
        w, h, bgra = shot
        rgb = bytearray(w * h * 3)
        rgb[0::3], rgb[1::3], rgb[2::3] = bgra[2::4], bgra[1::4], bgra[0::4]
        Path(path).write_bytes(gfx.png_encode(w, h, bytes(rgb), channels=3))
        return True

    def report(self) -> str:
        running = [a.name for a, s in zip(self.apps, self.states) if s]
        return (f"rows={len(self.rows)} view={self.view} hidden={len(self.hidden_apps)} "
                f"theme={self.pal.name} scale={self.s:.2f} running={running} "
                f"callback_errors={self.callback_errors} note={self.file_message[0]!r}")


# ============================================================================= entry point
def _setup_logging() -> None:
    path = os.environ.get("LAUNCHER_LOG") or LOG_FILE
    try:
        handler = logging.handlers.RotatingFileHandler(path, maxBytes=100_000, backupCount=1, encoding="utf-8")
    except OSError:
        return
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)


def _parse(argv: Optional[list[str]]) -> argparse.Namespace:
    ap = argparse.ArgumentParser(prog="launcher", description="One-click launcher for my tools.")
    ap.add_argument("--apps", default=str(DEFAULT_APPS), help="path to apps.json (default: next to the launcher)")
    ap.add_argument("--smoke-test", nargs="?", const=2.0, type=float, metavar="SECONDS",
                    help="build the window, close it after SECONDS (default 2) and exit 0 if nothing went wrong")
    ap.add_argument("--press", default="", help="with --smoke-test: keys to press once the window is up, e.g. 1")
    ap.add_argument("--snapshot", default="", help="with --smoke-test: save a PNG of the window here")
    ap.add_argument("--invisible", action="store_true", help="with --smoke-test: keep the window fully transparent")
    ap.add_argument("--single-instance", action="store_true",
                    help="with --smoke-test: behave like a normal start (one window at a time)")
    ap.add_argument("--instance-id", default="",
                    help="testing aid: use a separate single-instance lock and window title, so a test run "
                         "never meets (or focuses) the real launcher")
    ap.add_argument("--theme", choices=("light", "dark"), help="force a theme instead of following Windows")
    ap.add_argument("--view", choices=("icons", "cards"), help="force icon grid or compact card view")
    return ap.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = _parse(argv)
    _setup_logging()
    smoke = args.smoke_test is not None
    try:
        winutil.enable_dpi_awareness()
        winutil.set_app_user_model_id()
        tag = args.instance_id.strip()
        title = winutil.WINDOW_TITLE + (f" [{tag}]" if tag else "")
        lock = "Local\\ClodCode.AppLauncher.Instance" + (f".{tag}" if tag else "")
        if (not smoke or args.single_instance) and not winutil.acquire_single_instance(lock):
            winutil.focus_existing_window(title)
            log.info("already open - brought the existing window forward")
            if smoke and sys.stdout:
                print("already open - brought the existing window forward")
            return 0
        apps_path = Path(args.apps)
        if apps_path == DEFAULT_APPS:
            config.ensure_file(apps_path)
        root = tk.Tk()
        root.withdraw()
        if smoke and args.invisible:
            root.attributes("-alpha", 0.0)
        app = LauncherApp(
            root, apps_path,
            dark=None if not args.theme else args.theme == "dark",
            title=title,
            view=args.view,
        )
        root.deiconify()
        root.lift()
        root.focus_force()
        log.info("started (%s)", app.report())
        if smoke:
            def script() -> None:
                if args.press:
                    app.press_keys(args.press)
                if args.snapshot:
                    ok = app.snapshot(args.snapshot)
                    log.info("snapshot %s -> %s", args.snapshot, "saved" if ok else "FAILED")

            root.after(int(min(args.smoke_test * 1000, 1000)), script)
            root.after(int(args.smoke_test * 1000), app.close)
        root.mainloop()
        summary = app.report()
        log.info("closed (%s)", summary)
        if smoke:
            log.info("smoke test %s", "FAILED" if app.callback_errors else "passed")
            if sys.stdout:
                print(("smoke test FAILED: " if app.callback_errors else "smoke test passed: ") + summary)
        return 1 if (smoke and app.callback_errors) else 0
    except Exception as exc:
        log.exception("fatal")
        if smoke:
            if sys.stdout:
                print(f"smoke test FAILED: {type(exc).__name__}: {exc}")
            return 1
        winutil.show_error_box(f"The launcher hit an error and has to close:\n\n{type(exc).__name__}: {exc}\n\n"
                               f"Details are in {LOG_FILE}")
        return 1

"""The Launchpad window (tkinter, pure stdlib).

Modern studio-grade desktop launcher supporting two views (saved in ``layout.view``,
defaulting to ``"icons"``):
- ``"icons"``: crisp full-tile card grid with subtle per-category accents, 4x-supersampled
  SDF vector icons, collapsible category section headers (``group``), ``▾`` sub-menus
  (``menu``), live running status border + dot, hover/two-click zero-shift ``Stop`` pill,
  smart 2D responsive resizing (shrinking height scales tiles and pulls rows across before
  falling back to a slim custom scrollbar), and a ``Drawer (N)`` popover for hidden apps.
- ``"cards"``: compact horizontal list rows with matching palette and two-click ``Stop``.

Includes a fixed-height top command bar (live search, view/telemetry/theme toggles),
category filter chips (including a one-click ``Running`` filter), and a compact live
UtilityBelt telemetry panel reading LibreHardwareMonitor (with stdlib Windows fallback).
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

from . import commands, config, gfx, icons, procs, props, telemetry, usage, vpn, winutil
from . import stop as stopmod
from .commands import LaunchError
from .config import App
from .telemetry import TelemetrySampler, TelemetrySnapshot
from .theme import Palette, category_accent, palette_for
from .vpn import VpnEntry, VpnSnapshot

HERE = Path(__file__).resolve().parent.parent
DEFAULT_APPS = HERE / "apps.json"
ICON_FILE = HERE / "launcher.ico"
LOG_FILE = HERE / "launcher.log"

log = logging.getLogger("applauncher")

# Classic card/list layout in logical pixels at 100% display scaling.
W = 360
PAD = 16
ROW_H = 56
GAP = 8
RADIUS = 8
ICON = 32
BTN_H = 30
BAR_PAD = 9
STATUS_H = 26
DOT = 9
KEYCAP = 22
MIN_CARD = 260                     # cards never get narrower; a wider window fits more columns
STOP_W, STOP_H = 52, 26            # small "Stop" pill on a running card
ARMED_W, ARMED_H = 72, 36          # after the first click: "Click again to stop"
STOPPING_W = 68

# Modern full-tile icon grid layout in logical pixels at 100% display scaling.
W_ICONS = 620                      # fits 5 crisp icon columns out of the box when no saved width
MIN_W_ICONS = 380
TILE_W = 104
TILE_H = 88
TILE_GAP_X = 8
TILE_GAP_Y = 8
CARD_R = 8
SQUIRCLE = 44                      # inner icon plate inside each tile card
SQUIRCLE_R = 8
TILE_ART = 29
TILE_DOT = 10
TILE_STOP_W, TILE_STOP_H = 34, 16
TILE_ARMED_W, TILE_ARMED_H = 52, 18
TILE_STOPPING_W = 60
MENU_BADGE_W, MENU_BADGE_H = 20, 16
MENU_BADGE_WIDE_W = 30
SECTION_H = 22
SECTION_GAP_TOP = 11
SECTION_GAP_BOTTOM = 5

# Discrete scale ladder for smooth, fast vertical auto-compacting.
SCALE_STEPS: tuple[float, ...] = (1.0, 0.94, 0.88, 0.82, 0.76, 0.70, 0.64, 0.58)

# Fixed-height top chrome strips (zero layout shift across live updates).
CMD_H = 44
FILTER_H = 34
TELEM_FULL_H = 50
TELEM_SLIM_H = 30

SCROLLBAR_W = 6

RESIZE_MS = 75                     # wait briefly for drag pause before re-laying out
ARM_MS = 3000                      # how long the first Stop click stays armed
CLOSE_GRACE_S = 6.0                # closing the window waits this long for a stop in progress
RUNNING_EVERY_MS = 3000
FILE_EVERY_MS = 1500
TELEMETRY_EVERY_MS = 2500
VPN_EVERY_MS = 5000
HINT_DELAY_OK = 4500
HINT_DELAY_ERR = 12000


def blend(a: str, b: str, t: float) -> str:
    ra, rb = gfx.hex_to_rgb(a), gfx.hex_to_rgb(b)
    return gfx.rgb_to_hex(tuple(round(x * (1 - t) + y * t) for x, y in zip(ra, rb)))  # type: ignore[arg-type]


def _short_chip_label(name: str, compact: bool = False) -> str:
    txt = name.strip()
    if not compact:
        return txt
    if "&" in txt:
        head = txt.split("&", 1)[0].strip()
        if len(head) >= 4:
            return head
    parts = txt.split()
    return parts[0] if parts else txt


@dataclass
class _Row:
    y: int
    x: int = 0
    w: int = 0
    h: int = 0
    sx: int = 0
    sy: int = 0
    well_sz: int = SQUIRCLE
    accent: str = "#38bdf8"
    bg: int = 0
    well_id: int = 0
    sub: int = 0
    dot: int = 0
    stop_img: int = 0
    stop_txt: int = 0
    stop_right: int = 0     # right edge of the Stop pill in cards mode
    dot_x: int = 0
    sub_w: int = 999
    detectable: bool = False
    has_menu: bool = False
    menu_w: int = MENU_BADGE_W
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
                 view: Optional[str] = None, show_telemetry: Optional[bool] = None) -> None:
        self.root = root
        self.apps_path = Path(apps_path)
        self.scan = scan
        self.launch_fn = launch_fn
        self.edit_fn = edit_fn
        self.stop_fn = stop_fn or (lambda app, apps: stopmod.stop_app(app, apps, scan=self.scan))
        self.threaded = threaded
        self._timers_enabled = timers
        self._forced_dark = dark
        self._forced_view = view if view in ("icons", "cards") else None
        self._file_theme = "system"

        self.all_apps: list[App] = []
        self.unfiltered_apps: list[App] = []
        self.apps: list[App] = []
        self.hidden_apps: list[App] = []
        self._all_states: dict[str, Optional[bool]] = {}
        self.states: list[Optional[bool]] = []
        self.rows: list[_Row] = []
        self._content_h: int = 0
        self.tile_scale: float = 1.0
        self._telem_compact: bool = False
        self.telemetry_enabled: bool = timers if show_telemetry is None else bool(show_telemetry)
        self._telem_sampler: Optional[TelemetrySampler] = TelemetrySampler() if self.telemetry_enabled else None
        self._telem_snap: TelemetrySnapshot = TelemetrySnapshot()
        self._telem_busy: bool = False
        self._telem_result: Optional[tuple[TelemetrySnapshot]] = None

        self.active_filter: str = "all"             # "all" | "running" | <group name>
        self.search_query: str = ""
        self._collapsed_groups: set[str] = set()
        self._search_var = tk.StringVar(master=root, value="")
        self._search_has_focus: bool = False
        self._setting_search: bool = False

        self.cursor: Optional[int] = None           # keyboard selection
        self.hover: Optional[tuple] = None          # ("row", i) | ("stop", i) | ("menu", i) | ("hdr", id) | ...
        self.pressed: Optional[tuple] = None
        self.armed: Optional[int] = None            # row whose Stop was clicked once
        self._armed_app: Optional[App] = None
        self._armed_after: Optional[str] = None
        self._stopping: list[App] = []              # stops in progress
        self._stop_results: list = []               # (app, StopResult) handed over by worker threads
        self._stop_threads: list[threading.Thread] = []
        self.callback_errors = 0
        self.file_message = ("", "hint")            # (text, kind) shown while nothing else is
        self._file_stamp: Optional[tuple] = None
        self._status_after: Optional[str] = None
        self._timers: set[str] = set()
        self._scanning = False
        self._scan_result = None
        self._closed = False
        self._drawn = False

        self._icon_cache: dict[tuple, Optional[tk.PhotoImage]] = {}
        self._card_cache: dict[tuple, tk.PhotoImage] = {}
        self._images: dict[str, tk.PhotoImage] = {}
        self._hdr_images: list[tk.PhotoImage] = []
        self._telem_images: list[tk.PhotoImage] = []
        self._keep: list[tk.PhotoImage] = []
        self._btn_rects: dict[str, tuple[int, int, int, int]] = {}
        self._hdr_rects: dict[str, tuple[int, int, int, int]] = {}
        self._section_rects: list[tuple[str, tuple[int, int, int, int]]] = []
        self._section_run_items: dict[str, tuple[int, list[int]]] = {}
        self._reset_rect: Optional[tuple[int, int, int, int]] = None
        self._search_rect: tuple[int, int, int, int] = (0, 0, 0, 0)
        self._clear_rect: Optional[tuple[int, int, int, int]] = None
        self._scroll_thumb_rect: Optional[tuple[int, int, int, int]] = None
        self._scroll_drag: Optional[tuple[int, float]] = None
        self._drawer_win: Optional[tk.Toplevel] = None
        self._vpn_win: Optional[tk.Toplevel] = None
        self._vpn_snap: VpnSnapshot = VpnSnapshot()
        self._vpn_busy: set[str] = set()
        self._vpn_poll_busy: bool = False
        self._vpn_poll_res: Optional[tuple[VpnSnapshot]] = None
        self._vpn_toggle_res: list[tuple[str, bool, str]] = []
        self._btn_items: dict[str, int] = {}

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
        self.view_h: int = self.px(self._layout["height"]) if "height" in self._layout else 0
        self._set_size: Optional[tuple[int, int]] = None
        self._resize_after: Optional[str] = None
        self.cols, self.card_w = 1, self.px(TILE_W if self.view == "icons" else (W - 2 * PAD))
        self.tile_h: int = self.px(TILE_H)
        self.pal: Palette = palette_for(self._is_dark())
        root.configure(bg=self.pal.window)

        self.header = tk.Canvas(root, highlightthickness=0, bd=0, bg=self.pal.surface, takefocus=0)
        self.search_entry = tk.Entry(
            self.header, textvariable=self._search_var,
            bd=0, highlightthickness=0, relief="flat",
            bg=self.pal.surface_alt, fg=self.pal.text,
            insertbackground=self.pal.accent,
            selectbackground=self.pal.accent, selectforeground=self.pal.on_accent,
            font=self.f_search,
        )
        self._search_win_id: Optional[int] = None
        self.list = tk.Canvas(root, highlightthickness=0, bd=0, bg=self.pal.window, takefocus=0)
        self.bar = tk.Canvas(root, highlightthickness=0, bd=0, bg=self.pal.surface, takefocus=0)
        self._search_var.trace_add("write", self._on_search_changed)

        self.header.pack(side="top", fill="x")
        self.bar.pack(side="bottom", fill="x")
        self.list.pack(side="top", fill="both", expand=True)

        self._apply_minsize()
        self._bind()
        self._build_images()
        self.reload(force=True)
        if not self._drawn:
            self._draw_rows()
        self._draw_header()
        self._draw_bar()
        self._resize(first=True)
        self.show_hint()
        if timers:
            self._later(FILE_EVERY_MS, self._file_tick)
            self._later(RUNNING_EVERY_MS, self._running_tick)
            self._later(120, lambda: self._refresh_vpn(detailed=False))
            self._later(VPN_EVERY_MS, self._vpn_tick)
            if self.telemetry_enabled:
                self._later(80, self._refresh_telemetry)
                self._later(TELEMETRY_EVERY_MS, self._telemetry_tick)
        self.refresh_running()

    def _apply_minsize(self) -> None:
        min_w = MIN_W_ICONS if self.view == "icons" else W
        min_h = self._header_height(compact_telem=True) + self._bar_height() + self.px(120)
        self.root.minsize(self.px(min_w), min_h)

    # ------------------------------------------------------------------ chrome heights
    def _has_filter_row(self) -> bool:
        if self.view == "icons":
            return bool(self._group_order()) or len(self.unfiltered_apps) > 0
        return bool(self._group_order()) or self.active_filter != "all"

    def _show_telemetry_strip(self) -> bool:
        return self.telemetry_enabled and (self._timers_enabled or self._telem_snap.source != "")

    def _header_height(self, compact_telem: Optional[bool] = None) -> int:
        h = self.px(CMD_H)
        if self._has_filter_row():
            h += self.px(FILTER_H)
        if self._show_telemetry_strip():
            slim = self._telem_compact if compact_telem is None else compact_telem
            h += self.px(TELEM_SLIM_H if slim else TELEM_FULL_H)
        return h

    def _bar_is_single_row(self) -> bool:
        return self.view_w >= self.px(520)

    def _bar_height(self) -> int:
        if self._bar_is_single_row():
            return self.px(BAR_PAD * 2 + BTN_H)
        return self.px(BAR_PAD + BTN_H + 8 + STATUS_H)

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

    def spx(self, n: float, scale: Optional[float] = None) -> int:
        sc = self.tile_scale if scale is None else scale
        return int(round(n * self.s * sc))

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
        mono = ("Cascadia Mono" if "Cascadia Mono" in families
                else "Consolas" if "Consolas" in families
                else "Courier New")
        weight = "normal" if semi != base else "bold"

        self.f_brand = tkfont.Font(root=self.root, family=semi, size=10, weight=weight)
        self.f_search = tkfont.Font(root=self.root, family=base, size=9)
        self.f_chip = tkfont.Font(root=self.root, family=semi, size=8, weight=weight)
        self.f_chip_num = tkfont.Font(root=self.root, family=mono, size=7)
        self.f_name = tkfont.Font(root=self.root, family=semi, size=10, weight=weight)
        self.f_tile = tkfont.Font(root=self.root, family=semi, size=8, weight=weight)
        self.f_tile_lg = tkfont.Font(root=self.root, family=semi, size=9, weight=weight)
        self.f_tile_md = tkfont.Font(root=self.root, family=semi, size=8, weight=weight)
        self.f_tile_sm = tkfont.Font(root=self.root, family=semi, size=7, weight=weight)
        self.f_section = tkfont.Font(root=self.root, family=semi, size=8, weight=weight)
        self.f_sub = tkfont.Font(root=self.root, family=base, size=8)
        self.f_btn = tkfont.Font(root=self.root, family=semi, size=9, weight=weight)
        self.f_btn_sm = tkfont.Font(root=self.root, family=semi, size=8, weight=weight)
        self.f_key = tkfont.Font(root=self.root, family=mono, size=7)
        self.f_status = tkfont.Font(root=self.root, family=base, size=8)
        self.f_badge = tkfont.Font(root=self.root, family=semi, size=13, weight=weight)
        self.f_stop = tkfont.Font(root=self.root, family=semi, size=8, weight=weight)
        self.f_stop_sm = tkfont.Font(root=self.root, family=semi, size=7, weight=weight)
        self.f_telem_lbl = tkfont.Font(root=self.root, family=semi, size=7, weight=weight)
        self.f_telem_val = tkfont.Font(root=self.root, family=mono, size=9, weight="bold")
        self.f_telem_sub = tkfont.Font(root=self.root, family=mono, size=7)

    def _tile_font(self, scale: Optional[float] = None) -> tkfont.Font:
        sc = self.tile_scale if scale is None else scale
        if sc >= 0.90:
            return self.f_tile_lg
        if sc >= 0.72:
            return self.f_tile_md
        return self.f_tile_sm

    def _photo(self, png: bytes) -> tk.PhotoImage:
        return tk.PhotoImage(master=self.root, data=gfx.png_b64(png))

    def _fit(self, text: str, font: tkfont.Font, max_w: int) -> str:
        if max_w <= 8:
            return "…"
        if font.measure(text) <= max_w:
            return text
        while text and font.measure(text + "…") > max_w:
            text = text[:-1]
        return text.rstrip() + "…"

    def _fit_tile_label(self, text: str, max_w: int, font: Optional[tkfont.Font] = None,
                        max_lines: int = 2) -> str:
        """Fit a tile label onto 1 or at most *max_lines* clean balanced lines within *max_w*."""
        fn = font or self._tile_font()
        text = " ".join(text.split())
        if not text:
            return ""
        if max_lines <= 1 or fn.measure(text) <= max_w:
            return self._fit(text, fn, max_w)
        words = text.split(" ")
        if len(words) >= 2:
            line1 = ""
            split_at = 0
            for idx, word in enumerate(words):
                cand = word if not line1 else f"{line1} {word}"
                if fn.measure(cand) <= max_w:
                    line1 = cand
                    split_at = idx + 1
                else:
                    break
            if split_at == 0:
                line1 = self._fit(words[0], fn, max_w)
                rest = " ".join(words[1:])
            else:
                rest = " ".join(words[split_at:])
            if not rest:
                return line1
            line2 = self._fit(rest, fn, max_w)
            return f"{line1}\n{line2}"
        return self._fit(text, fn, max_w)

    # ------------------------------------------------------------------ partitioning, groups & filters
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

    def _group_order(self) -> list[str]:
        if not any(getattr(a, "group", "").strip() for a in self.unfiltered_apps):
            return []
        seen: list[str] = []
        for a in self.unfiltered_apps:
            g = getattr(a, "group", "").strip() or "Apps"
            if g not in seen:
                seen.append(g)
        return seen

    def _group_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for a in self.unfiltered_apps:
            g = getattr(a, "group", "").strip() or "Apps"
            counts[g] = counts.get(g, 0) + 1
        return counts

    def _running_count(self) -> int:
        return sum(1 for a in self.unfiltered_apps if self._all_states.get(a.name) is True)

    def _running_in_group(self, group: str) -> int:
        return sum(
            1 for a in self.unfiltered_apps
            if (getattr(a, "group", "").strip() or "Apps") == group and self._all_states.get(a.name) is True
        )

    def _filter_apps(self) -> list[App]:
        base = self.unfiltered_apps
        flt = self.active_filter
        if flt == "running":
            base = [a for a in base if self._all_states.get(a.name) is True]
        elif flt != "all":
            base = [a for a in base if (getattr(a, "group", "").strip() or "Apps") == flt]
        q = self.search_query.strip().lower()
        if q:
            tokens = q.split()
            matched: list[App] = []
            for a in base:
                hay = " ".join((
                    a.name,
                    a.short_name,
                    a.group,
                    a.note,
                    " ".join(m.name for m in getattr(a, "menu", ())),
                )).lower()
                if all(tok in hay for tok in tokens):
                    matched.append(a)
            return matched
        return list(base)

    def _sync_filtered(self, *, redraw: bool = True, reset_scroll: bool = False) -> None:
        valid_groups = set(self._group_order())
        if self.active_filter not in ("all", "running") and self.active_filter not in valid_groups:
            self.active_filter = "all"
        new_apps = self._filter_apps()
        changed = new_apps != self.apps
        self.apps = new_apps
        self.states = [self._all_states.get(a.name) for a in self.apps]
        if changed:
            self.disarm(repaint=False)
            self.cursor = None if self.cursor is None or self.cursor >= len(self.apps) else self.cursor
            self.hover = None if (self.hover and self.hover[0] in ("row", "stop", "menu", "sec")) else self.hover
            self.pressed = None
        if reset_scroll:
            try:
                self.list.yview_moveto(0.0)
            except tk.TclError:
                pass
        if redraw:
            self._draw_rows()
            self._draw_header()
            self._draw_bar()
            self.show_hint()

    def set_filter(self, flt: str) -> None:
        if flt == self.active_filter:
            return
        self.active_filter = flt
        self._sync_filtered(redraw=True, reset_scroll=True)

    def set_search(self, query: str) -> None:
        if query == self.search_query:
            return
        self.search_query = query
        if self._search_var.get() != query:
            self._setting_search = True
            try:
                self._search_var.set(query)
            finally:
                self._setting_search = False
        self._sync_filtered(redraw=True, reset_scroll=True)

    def reset_filters(self) -> None:
        self.active_filter = "all"
        self.search_query = ""
        if self._search_var.get():
            self._setting_search = True
            try:
                self._search_var.set("")
            finally:
                self._setting_search = False
        self._sync_filtered(redraw=True, reset_scroll=True)

    def toggle_group_collapsed(self, group: str) -> None:
        if group in self._collapsed_groups:
            self._collapsed_groups.remove(group)
        else:
            self._collapsed_groups.add(group)
        self._draw_rows()
        self._draw_header()

    def toggle_telemetry(self) -> None:
        self.telemetry_enabled = not self.telemetry_enabled
        if self.telemetry_enabled and self._telem_sampler is None:
            self._telem_sampler = TelemetrySampler()
            if self._timers_enabled:
                self._refresh_telemetry()
                self._later(TELEMETRY_EVERY_MS, self._telemetry_tick)
        self._apply_minsize()
        self._relayout()
        if self._fit_height:
            self._resize()

    def toggle_theme(self) -> None:
        new_dark = not self.pal.dark
        if self._forced_dark is not None:
            self._forced_dark = new_dark
        else:
            self._file_theme = "dark" if new_dark else "light"
            try:
                config.set_top_level(self.apps_path, "theme", self._file_theme)
                self._file_stamp = self._stamp()
            except (OSError, ValueError) as exc:
                log.warning("could not save theme: %s", exc)
        self.set_theme(new_dark)

    def reset_zoom(self) -> None:
        """Snap window height back so tiles display at crisp 100% scale."""
        self._fit_height = True
        self.tile_scale = 1.0
        self._telem_compact = False
        self._relayout()
        self._resize()
        self._save_layout()

    def _find_utilitybelt(self) -> Optional[App]:
        for a in self.all_apps:
            nm = a.name.strip().lower().replace(" ", "")
            if nm == "utilitybelt":
                return a
        return None

    def launch_utilitybelt(self) -> None:
        ub = self._find_utilitybelt()
        if ub is not None:
            self._do_launch(ub, usage_name=ub.name)

    def _on_search_changed(self, *_args) -> None:
        if self._setting_search or self._closed:
            return
        q = self._search_var.get()
        if q != self.search_query:
            self.search_query = q
            self._sync_filtered(redraw=True, reset_scroll=True)

    def _focus_search(self) -> None:
        try:
            self._search_has_focus = True
            self._draw_header()
            self.search_entry.focus_set()
            self.search_entry.select_range(0, "end")
            self.search_entry.icursor("end")
        except tk.TclError:
            pass

    def _sections(self) -> list[tuple[Optional[str], list[int]]]:
        """Return [(header_or_None, [indices_into_self_apps])] for icon-grid rendering."""
        if not self.apps:
            return []
        if not any(getattr(a, "group", "").strip() for a in self.apps):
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

    # ------------------------------------------------------------------ images & caches
    def _tile_card_image(self, tw: int, th: int, state: str, accent: str) -> tk.PhotoImage:
        p = self.pal
        key = ("card", p.name, tw, th, state, accent)
        img = self._card_cache.get(key)
        if img is not None:
            return img
        if len(self._card_cache) > 220:
            self._card_cache.clear()
        rgb = gfx.hex_to_rgb
        bg = rgb(p.window)
        r = max(5.0, min(self.spx(CARD_R), th / 4.0))
        bw = max(1.0, float(round(self.s)))
        ring = bw * 2.0
        acc_rgb = rgb(accent)
        run_rgb = rgb(p.running_border)
        accent_h = max(2, round(2 * self.s))

        if state == "pressed":
            png = gfx.tile_card_png(
                tw, th, r, rgb(p.tile_pressed_top), rgb(p.tile_pressed_bottom),
                bg=bg, border=acc_rgb, border_w=bw, sheen=0.01,
                top_accent=acc_rgb, accent_h=accent_h, accent_alpha=0.85,
            )
        elif state == "focus_hover":
            png = gfx.tile_card_png(
                tw, th, r, rgb(p.tile_hover_top), rgb(p.tile_hover_bottom),
                bg=bg, border=rgb(p.accent), border_w=ring, sheen=0.06,
                top_accent=acc_rgb, accent_h=accent_h, accent_alpha=0.95,
            )
        elif state == "focus":
            png = gfx.tile_card_png(
                tw, th, r, rgb(p.tile_top), rgb(p.tile_bottom),
                bg=bg, border=rgb(p.accent), border_w=ring, sheen=0.04,
            )
        elif state == "running_hover":
            top = rgb(blend(p.tile_hover_top, p.running_border, 0.08 if p.dark else 0.06))
            bot = rgb(blend(p.tile_hover_bottom, p.running_border, 0.04 if p.dark else 0.03))
            edge = rgb(blend(p.tile_hover_border, p.running_border, 0.78))
            png = gfx.tile_card_png(
                tw, th, r, top, bot, bg=bg, border=edge, border_w=bw, sheen=0.07,
                top_accent=run_rgb, accent_h=accent_h, accent_alpha=0.95,
            )
        elif state == "running":
            top = rgb(blend(p.tile_top, p.running_border, 0.06 if p.dark else 0.04))
            bot = rgb(blend(p.tile_bottom, p.running_border, 0.02))
            edge = rgb(blend(p.tile_border, p.running_border, 0.56))
            png = gfx.tile_card_png(
                tw, th, r, top, bot, bg=bg, border=edge, border_w=bw, sheen=0.05,
                top_accent=run_rgb, accent_h=accent_h, accent_alpha=0.88,
            )
        elif state == "hover":
            top = rgb(blend(p.tile_hover_top, accent, 0.05 if p.dark else 0.04))
            bot = rgb(p.tile_hover_bottom)
            edge = rgb(blend(p.tile_hover_border, accent, 0.52))
            png = gfx.tile_card_png(
                tw, th, r, top, bot, bg=bg, border=edge, border_w=bw, sheen=0.07,
                top_accent=acc_rgb, accent_h=accent_h, accent_alpha=0.88,
            )
        else:
            png = gfx.tile_card_png(
                tw, th, r, rgb(p.tile_top), rgb(p.tile_bottom),
                bg=bg, border=rgb(p.tile_border), border_w=bw, sheen=0.035 if p.dark else 0.0,
            )
        img = self._photo(png)
        self._card_cache[key] = img
        return img

    def _well_image(self, sz: int, accent: str, running: bool, hover: bool) -> tk.PhotoImage:
        p = self.pal
        key = ("well", p.name, sz, accent, running, hover)
        img = self._card_cache.get(key)
        if img is not None:
            return img
        if len(self._card_cache) > 220:
            self._card_cache.clear()
        rgb = gfx.hex_to_rgb
        tint_hex = p.running_border if running else accent
        base_fill = p.icon_well_hover if hover else p.icon_well
        mix = (0.14 if hover else 0.09) if p.dark else (0.11 if hover else 0.07)
        fill = rgb(blend(base_fill, tint_hex, mix))
        edge_mix = 0.34 if running else (0.28 if hover else 0.14)
        edge = rgb(blend(p.icon_well_border, tint_hex, edge_mix))
        r = max(4.0, sz * 0.18)
        png = gfx.rounded_rect_png(sz, sz, r, fill, None, edge, max(1.0, round(self.s)))
        img = self._photo(png)
        self._card_cache[key] = img
        return img

    def _build_images(self) -> None:
        p, px = self.pal, self.px
        bg = gfx.hex_to_rgb(p.window)
        surf = gfx.hex_to_rgb(p.surface)
        rgb = gfx.hex_to_rgb
        border = max(1, round(self.s))
        ring = border * 2
        r = px(RADIUS)
        self._compute_layout()
        rw, rh = self.card_w, px(ROW_H)
        sc = self.tile_scale
        images: dict[str, tk.PhotoImage] = {}
        drawer_count = len(self.hidden_apps)
        self._images_for = (p.name, self.view, self.card_w, self.view_w, round(sc, 3), drawer_count > 0)

        def rr(w, h, fill, edge=None, edge_w=0, radius=r, opaque=True, canvas_bg=bg):
            png = gfx.rounded_rect_png(max(4, w), max(4, h), radius, rgb(fill),
                                       canvas_bg if opaque else None,
                                       rgb(edge) if edge else None, edge_w)
            return self._photo(png)

        # Classic card / list row shapes
        cw = max(px(80), rw)
        run_card_edge = blend(p.card_border, p.running_border, 0.55)
        run_card_hover_edge = blend(p.card_hover_border, p.running_border, 0.72)
        images["row"] = rr(cw, rh, p.card, p.card_border, border)
        images["row_hover"] = rr(cw, rh, p.card_hover, p.card_hover_border, border)
        images["row_pressed"] = rr(cw, rh, p.card_pressed, p.card_hover_border, border)
        images["row_focus"] = rr(cw, rh, p.card, p.accent, ring)
        images["row_focus_hover"] = rr(cw, rh, p.card_hover, p.accent, ring)
        images["row_running"] = rr(cw, rh, blend(p.card, p.running_border, 0.04), run_card_edge, border)
        images["row_running_hover"] = rr(cw, rh, blend(p.card_hover, p.running_border, 0.06), run_card_hover_edge, border)

        # Bottom bar buttons (+ Add app, Edit list, optional Drawer (N)) — sleek & restrained
        bh = px(BTN_H)
        br = px(6)
        single = self._bar_is_single_row()
        drawer_w = px(94 if single else 96) if drawer_count > 0 else 0
        if single:
            add_w = px(96)
            edit_w = px(76)
        else:
            reserved_right = (drawer_w + px(6)) if drawer_w else 0
            avail_left = max(px(160), self.view_w - px(2 * PAD) - reserved_right)
            edit_w = min(px(108), max(px(74), (avail_left - px(6)) // 2))
            add_w = max(px(90), min(avail_left - px(6) - edit_w, px(138)))
        btn_specs = [("add", add_w), ("edit", edit_w)]
        if drawer_w:
            btn_specs.append(("drawer", drawer_w))
        for name, bw in btn_specs:
            if name == "add":
                fills, edge = (p.accent, p.accent_hover, p.accent_pressed), None
            else:
                fills, edge = (p.secondary, p.secondary_hover, p.secondary_pressed), p.chip_border
            images[name] = rr(bw, bh, fills[0], edge, border, br, canvas_bg=surf)
            images[f"{name}_hover"] = rr(bw, bh, fills[1], edge, border, br, canvas_bg=surf)
            images[f"{name}_pressed"] = rr(bw, bh, fills[2], edge, border, br, canvas_bg=surf)
            images[f"{name}_focus"] = rr(bw, bh, fills[0], p.text, ring, br, canvas_bg=surf)
        self._btn_w = {"add": add_w, "edit": edit_w, "drawer": drawer_w}

        images["keycap"] = rr(px(KEYCAP), px(KEYCAP), p.keycap, p.keycap_border, border, px(5), opaque=False)
        images["dot"] = self._photo(gfx.circle_png(px(DOT), rgb(p.running), None))
        dot_sz = max(7, self.spx(TILE_DOT, max(0.75, sc)))
        images["tile_dot"] = self._photo(
            gfx.halo_dot_png(dot_sz, rgb(p.running), rgb(p.tile_top), halo_w=max(1.2, 1.5 * self.s))
        )
        self._tile_dot_sz = dot_sz

        # Sub-menu micro-badge (compact '▾' and roomy '▾ N')
        mh = max(13, self.spx(MENU_BADGE_H, max(0.78, sc)))
        mw_sm = max(16, self.spx(MENU_BADGE_W, max(0.78, sc)))
        mw_lg = max(24, self.spx(MENU_BADGE_WIDE_W, max(0.80, sc)))
        images["menu_badge"] = rr(mw_sm, mh, p.pill_bg, p.pill_border, border, px(4), opaque=False)
        images["menu_badge_hover"] = rr(mw_sm, mh, p.card_hover, p.accent, border, px(4), opaque=False)
        images["menu_badge_wide"] = rr(mw_lg, mh, p.pill_bg, p.pill_border, border, px(4), opaque=False)
        images["menu_badge_wide_hover"] = rr(mw_lg, mh, p.card_hover, p.accent, border, px(4), opaque=False)
        self._menu_dims = (mw_sm, mw_lg, mh)

        # Classic card Stop pills (preserving exact geometry for test_ui_stop.py)
        sw, sh, aw, ah, tw = px(STOP_W), px(STOP_H), px(ARMED_W), px(ARMED_H), px(STOPPING_W)
        tint = lambda amount: blend(p.card, p.danger, amount)   # noqa: E731
        images["stop"] = rr(sw, sh, p.card, p.card_border, border, px(6), opaque=False)
        images["stop_hover"] = rr(sw, sh, tint(0.14), p.danger, border, px(6), opaque=False)
        images["stop_pressed"] = rr(sw, sh, tint(0.26), p.danger, border, px(6), opaque=False)
        images["armed"] = rr(aw, ah, p.danger, None, 0, px(7), opaque=False)
        images["armed_hover"] = rr(aw, ah, p.danger_hover, None, 0, px(7), opaque=False)
        images["armed_pressed"] = rr(aw, ah, p.danger_pressed, None, 0, px(7), opaque=False)
        images["stopping"] = rr(tw, sh, p.card_pressed, p.card_border, border, px(6), opaque=False)

        # Icon-tile zero-shift top-right Stop pills (swap with the green running dot on hover)
        psc = max(0.84, sc)
        tsw = max(self.f_stop_sm.measure("Stop") + px(11), self.spx(TILE_STOP_W, psc))
        tsh = max(px(15), self.spx(TILE_STOP_H, psc))
        taw = max(self.f_stop_sm.measure("Confirm") + px(12), self.spx(TILE_ARMED_W, psc))
        tah = max(px(16), self.spx(TILE_ARMED_H, psc))
        ttw = max(self.f_stop_sm.measure("Stopping…") + px(10), self.spx(TILE_STOPPING_W, psc))
        pr = px(4)
        ptint = lambda amount: blend(p.pill_bg, p.danger, amount)  # noqa: E731
        images["tile_stop"] = rr(tsw, tsh, ptint(0.14), blend(p.pill_border, p.danger, 0.56), border, pr, opaque=False)
        images["tile_stop_hover"] = rr(tsw, tsh, ptint(0.32), p.danger, border, pr, opaque=False)
        images["tile_stop_pressed"] = rr(tsw, tsh, ptint(0.46), p.danger, border, pr, opaque=False)
        images["tile_armed"] = rr(taw, tah, p.danger, None, 0, pr, opaque=False)
        images["tile_armed_hover"] = rr(taw, tah, p.danger_hover, None, 0, pr, opaque=False)
        images["tile_armed_pressed"] = rr(taw, tah, p.danger_pressed, None, 0, pr, opaque=False)
        images["tile_stopping"] = rr(ttw, tsh, p.pill_bg, p.pill_border, border, pr, opaque=False)

        self._stop_size = {"idle": (sw, sh), "armed": (aw, ah), "stopping": (tw, sh)}
        self._tile_stop_size = {"idle": (tsw, tsh), "armed": (taw, tah), "stopping": (ttw, tsh)}
        self._images = images
        if len(self._icon_cache) > 420:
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

    def _tile_art_image(self, app: App, size: Optional[int] = None) -> tk.PhotoImage:
        """Crisp 4x-supersampled artwork for a tile icon plate: glyph:<motif>, .ico/.exe, or auto SDF glyph."""
        sz = max(16, size or self.spx(TILE_ART))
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
            png = gfx.rounded_rect_png(size, size, size * 0.24, gfx.hex_to_rgb(gfx.badge_color(name)), None)
            self._icon_cache[key] = self._photo(png)
        return self._icon_cache[key]  # type: ignore[return-value]

    # ------------------------------------------------------------------ smart 2D layout engine
    def _grid_metrics(self, sc: float, inner_w: int, sections: list[tuple[Optional[str], list[int]]]) -> tuple[int, int, int, int, int, int, int, int, int]:
        """Return (cols, tw, th, gx, gy, sh, sgt, sgb, total_h) for a candidate *sc*."""
        tw_min = max(self.px(60), round(self.px(TILE_W) * sc))
        th = max(self.px(56), round(self.px(TILE_H) * sc))
        gx = max(self.px(4), round(self.px(TILE_GAP_X) * sc))
        gy = max(self.px(4), round(self.px(TILE_GAP_Y) * sc))
        sh = max(self.px(16), round(self.px(SECTION_H) * sc))
        sgt = max(self.px(5), round(self.px(SECTION_GAP_TOP) * sc))
        sgb = max(self.px(3), round(self.px(SECTION_GAP_BOTTOM) * sc))
        pad_top = max(self.px(8), round(self.px(12) * sc))
        pad_bot = max(self.px(8), round(self.px(12) * sc))

        fit = max(1, (inner_w + gx) // (tw_min + gx))
        has_groups = any(h is not None for h, _ in sections)
        max_in_sec = max((len(idxs) for _, idxs in sections), default=1)
        if has_groups or len(self.apps) >= fit:
            cols = fit
        else:
            cols = max(1, min(fit, max_in_sec))

        raw_tw = (inner_w - (cols - 1) * gx) // max(1, cols)
        max_tw = round(tw_min * 1.24)
        tw = max(tw_min, min(raw_tw, max_tw))

        if not sections:
            return cols, tw, th, gx, gy, sh, sgt, sgb, pad_top + th + pad_bot

        y = pad_top
        for s_idx, (header, indices) in enumerate(sections):
            if header is not None:
                if s_idx > 0:
                    y += sgt
                y += sh
                if header in self._collapsed_groups and not self.search_query.strip():
                    continue
                y += sgb
            n_lines = max(1, -(-len(indices) // cols))
            y += n_lines * th + (n_lines - 1) * gy
        return cols, tw, th, gx, gy, sh, sgt, sgb, y + pad_bot

    def _compute_layout(self) -> None:
        inner_w = max(self.px(120), self.view_w - 2 * self.px(PAD))
        if self.view == "icons":
            sections = self._sections()
            if self._fit_height or self.view_h <= 0 or not sections:
                self.tile_scale = 1.0
                self._telem_compact = False
                cols, tw, th, *_ = self._grid_metrics(1.0, inner_w, sections)
                self.cols, self.card_w, self.tile_h = cols, tw, th
                return

            bar_h = self._bar_height()
            full_avail = max(self.px(70), self.view_h - self._header_height(compact_telem=False) - bar_h)
            slim_avail = max(self.px(70), self.view_h - self._header_height(compact_telem=True) - bar_h)

            # First try full telemetry with comfortable scales down to 0.76
            chosen_sc: Optional[float] = None
            chosen_compact = False
            for sc in SCALE_STEPS:
                if sc < 0.76 and self._show_telemetry_strip():
                    break
                cols, tw, th, *_, need_h = self._grid_metrics(sc, inner_w, sections)
                if need_h <= full_avail:
                    chosen_sc, chosen_compact = sc, False
                    self.cols, self.card_w, self.tile_h = cols, tw, th
                    break

            # If still taller, compact the telemetry strip into a sleek single line & solve down to 0.58
            if chosen_sc is None:
                for sc in SCALE_STEPS:
                    cols, tw, th, *_, need_h = self._grid_metrics(sc, inner_w, sections)
                    if need_h <= slim_avail:
                        chosen_sc = sc
                        chosen_compact = self._show_telemetry_strip()
                        self.cols, self.card_w, self.tile_h = cols, tw, th
                        break

            # Minimum readable scale reached -> enable slim scrollbar
            if chosen_sc is None:
                chosen_sc = SCALE_STEPS[-1]
                chosen_compact = self._show_telemetry_strip()
                cols, tw, th, *_ = self._grid_metrics(chosen_sc, inner_w, sections)
                self.cols, self.card_w, self.tile_h = cols, tw, th

            self.tile_scale = chosen_sc
            self._telem_compact = chosen_compact
        else:
            self.tile_scale = 1.0
            self.tile_h = self.px(ROW_H)
            gap = self.px(GAP)
            fit = max(1, (inner_w + gap) // (self.px(MIN_CARD) + gap))
            self.cols = max(1, min(fit, len(self.apps) or 1))
            self.card_w = (inner_w - (self.cols - 1) * gap) // self.cols
            if not self._fit_height and self.view_h > 0 and self._show_telemetry_strip():
                avail = self.view_h - self._header_height(compact_telem=False) - self._bar_height()
                self._telem_compact = avail < self.px(280)
            else:
                self._telem_compact = False

    def _lines(self) -> int:
        return max(1, -(-max(len(self.apps), 1) // max(1, self.cols)))

    def _content_height(self) -> int:
        if self.view == "icons":
            if self._content_h > 0:
                return self._content_h
            inner_w = max(self.px(120), self.view_w - 2 * self.px(PAD))
            *_, total = self._grid_metrics(self.tile_scale, inner_w, self._sections())
            return total
        n = self._lines()
        return self.px(PAD) + n * self.px(ROW_H) + (n - 1) * self.px(GAP) + self.px(PAD // 2)

    def _max_list_height(self) -> int:
        screen = self.root.winfo_screenheight()
        unit = TILE_H if self.view == "icons" else ROW_H
        chrome = self._header_height() + self._bar_height() + self.px(44)
        return max(self.px(unit) * 3, int(screen * 0.82) - chrome)

    def _visible_list_height(self) -> int:
        if not self._fit_height and self.view_h > 0:
            return max(self.px(80), self.view_h - self._header_height() - self._bar_height())
        return min(self._content_height(), self._max_list_height())

    def _width_for(self, cols: int) -> int:
        if self.view == "icons":
            gap, pad = self.px(TILE_GAP_X), 2 * self.px(PAD)
            width = pad + cols * self.px(TILE_W + 4) + (cols - 1) * gap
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
        self.unfiltered_apps, self.hidden_apps = self._partition_apps(self.all_apps)
        self.apps = self._filter_apps()
        self.states = [self._all_states.get(a.name) for a in self.apps]
        self.cursor = None
        self.hover = self.pressed = None
        if self._fit_height:
            self.view_w = self.px(W_ICONS if view == "icons" else max(W, 420))
        self._apply_minsize()
        self._build_images()
        self._draw_rows()
        self._draw_header()
        self._draw_bar()
        if self._fit_height:
            self._resize()
        self._save_layout()
        self.refresh_running()
        self.show_hint()

    def _relayout(self) -> None:
        old = (self.view, self.cols, self.card_w, round(self.tile_scale, 3), self._telem_compact)
        self._compute_layout()
        target_key = (self.pal.name, self.view, self.card_w, self.view_w, round(self.tile_scale, 3), len(self.hidden_apps) > 0)
        rebuilt = target_key != getattr(self, "_images_for", None)
        if rebuilt:
            self._build_images()
        cur = (self.view, self.cols, self.card_w, round(self.tile_scale, 3), self._telem_compact)
        if rebuilt or cur != old or not self.rows:
            self._draw_rows()
        else:
            vh = self._visible_list_height()
            self.list.configure(width=self.view_w, height=vh,
                                scrollregion=(0, 0, self.view_w, self._content_height()))
            self._draw_scrollbar()
        self._draw_header()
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
        min_w = self.px(MIN_W_ICONS if self.view == "icons" else W)
        min_h = self._header_height(compact_telem=True) + self._bar_height() + self.px(80)
        width = max(min_w, self.root.winfo_width())
        height = max(min_h, self.root.winfo_height())
        if width != self.view_w or (not self._fit_height and height != self.view_h):
            self.view_w = width
            if not self._fit_height:
                self.view_h = height
            self._relayout()
            if self._fit_height:
                self._resize()
        self._save_layout()

    def _save_layout(self) -> None:
        default_w = W_ICONS if self.view == "icons" else W
        layout: dict = {"width": round(self.view_w / self.s)}
        if not self._fit_height:
            h_px = self.view_h or self.root.winfo_height()
            layout["height"] = round(h_px / self.s)
        if self.view != "icons" or "view" in self._layout:
            layout["view"] = self.view
        if (layout.get("width") == default_w and "height" not in layout
                and layout.get("view", "icons") == "icons" and "view" not in self._layout):
            layout = {}
        if layout == self._layout:
            return
        try:
            config.set_top_level(self.apps_path, "layout", layout or None)
            self._layout = layout
            self._file_stamp = self._stamp()
        except (OSError, ValueError) as exc:
            log.warning("could not save the layout: %s", exc)

    # ------------------------------------------------------------------ drawing header & telemetry
    def _hdr_rr(self, w: int, h: int, r: float, fill: str, edge: Optional[str] = None,
                edge_w: float = 1.0, bg: Optional[str] = None, bucket: Optional[list] = None) -> tk.PhotoImage:
        rgb = gfx.hex_to_rgb
        png = gfx.rounded_rect_png(
            max(4, int(w)), max(4, int(h)), r,
            rgb(fill), rgb(bg) if bg else None,
            rgb(edge) if edge else None, edge_w if edge else 0.0,
        )
        img = self._photo(png)
        (self._hdr_images if bucket is None else bucket).append(img)
        return img

    def _draw_header(self) -> None:
        c, p, px = self.header, self.pal, self.px
        # Delete every canvas item except the persistent search Entry window to avoid focus flicker.
        for item in c.find_all():
            if item != self._search_win_id:
                c.delete(item)
        self._hdr_images.clear()
        self._hdr_rects.clear()
        self._clear_rect = None
        c.configure(bg=p.surface)
        self.search_entry.configure(
            bg=p.surface_alt, fg=p.text,
            insertbackground=p.accent,
            selectbackground=p.accent, selectforeground=p.on_accent,
        )

        w = self.view_w
        pad = px(PAD)
        cmd_h = px(CMD_H)
        bw = max(1, round(self.s))

        # --- Row 1: Command bar ---
        left_x = pad
        show_brand = w >= px(490)
        if show_brand:
            # Crisp 2x2 geometric studio brand mark
            ms = px(5)
            mg = px(2)
            mx0 = left_x
            my0 = (cmd_h - (ms * 2 + mg)) // 2
            c.create_rectangle(mx0, my0, mx0 + ms, my0 + ms, fill=p.accent, outline="")
            c.create_rectangle(mx0 + ms + mg, my0, mx0 + ms * 2 + mg, my0 + ms, fill=p.cool, outline="")
            c.create_rectangle(mx0, my0 + ms + mg, mx0 + ms, my0 + ms * 2 + mg, fill=p.warn, outline="")
            c.create_rectangle(mx0 + ms + mg, my0 + ms + mg, mx0 + ms * 2 + mg, my0 + ms * 2 + mg,
                               fill=p.subtle, outline="")
            tx = mx0 + ms * 2 + mg + px(8)
            tid = c.create_text(tx, cmd_h // 2, anchor="w", text="Launchpad", fill=p.text, font=self.f_brand)
            bbox = c.bbox(tid)
            left_x = (bbox[2] + px(14)) if bbox else (tx + px(80))

        # Right-side control cluster: [Grid|List] [VPN] [Telemetry] [Theme]
        ch = px(26)
        cy0 = (cmd_h - ch) // 2
        rx = w - pad

        # Theme button
        th_w = px(28)
        th_box = (rx - th_w, cy0, rx, cy0 + ch)
        self._hdr_rects["theme"] = th_box
        self._paint_hdr_btn("theme", th_box, icon="theme")
        rx = th_box[0] - px(6)

        # Telemetry toggle button
        if self._timers_enabled or self.telemetry_enabled:
            tm_w = px(28)
            tm_box = (rx - tm_w, cy0, rx, cy0 + ch)
            self._hdr_rects["telem_toggle"] = tm_box
            self._paint_hdr_btn("telem_toggle", tm_box, icon="telem", active=self.telemetry_enabled)
            rx = tm_box[0] - px(6)

        # VPN button (shield + label when wide, shield-only when narrow)
        vpn_wide = w >= px(520)
        vpn_w = px(58 if vpn_wide else 28)
        vpn_box = (rx - vpn_w, cy0, rx, cy0 + ch)
        self._hdr_rects["vpn"] = vpn_box
        self._paint_vpn_btn(vpn_box, show_label=vpn_wide)
        rx = vpn_box[0] - px(6)

        # Segmented view switch (Grid | List)
        wide_seg = w >= px(580)
        seg_gw = px(58 if wide_seg else 28)
        seg_lw = px(52 if wide_seg else 28)
        seg_w = seg_gw + seg_lw
        sx0 = rx - seg_w
        seg_bg = self._hdr_rr(seg_w, ch, px(6), p.chip_bg, p.chip_border, bw, bg=p.surface)
        c.create_image(sx0, cy0, anchor="nw", image=seg_bg)

        grid_box = (sx0 + bw, cy0 + bw, sx0 + seg_gw, cy0 + ch - bw)
        list_box = (sx0 + seg_gw, cy0 + bw, sx0 + seg_w - bw, cy0 + ch - bw)
        self._hdr_rects["view_icons"] = grid_box
        self._hdr_rects["view_cards"] = list_box
        self._paint_seg_half("view_icons", grid_box, "Grid" if wide_seg else "", active=self.view == "icons", kind="grid")
        self._paint_seg_half("view_cards", list_box, "List" if wide_seg else "", active=self.view == "cards", kind="list")
        rx = sx0 - px(10)

        # Center recessed search box
        sr_h = px(28)
        sr_y0 = (cmd_h - sr_h) // 2
        sr_x0 = left_x
        sr_x1 = max(sr_x0 + px(110), rx)
        # Keep search centered and pleasantly bounded on ultra-wide windows
        max_sr = px(380)
        if sr_x1 - sr_x0 > max_sr and show_brand:
            extra = (sr_x1 - sr_x0 - max_sr) // 2
            sr_x0 += extra
            sr_x1 -= extra
        self._search_rect = (sr_x0, sr_y0, sr_x1, sr_y0 + sr_h)
        sr_edge = p.accent if self._search_has_focus else p.chip_border
        sr_img = self._hdr_rr(sr_x1 - sr_x0, sr_h, px(6), p.surface_alt, sr_edge, bw, bg=p.surface)
        c.create_image(sr_x0, sr_y0, anchor="nw", image=sr_img)

        # Crisp vector magnifying glass
        gx = sr_x0 + px(12)
        gy = sr_y0 + sr_h // 2 - px(1)
        gr = px(4)
        glass_c = p.accent if self._search_has_focus else p.muted
        c.create_oval(gx - gr, gy - gr, gx + gr, gy + gr, outline=glass_c, width=max(1.2, 1.3 * self.s))
        c.create_line(gx + gr - 1, gy + gr - 1, gx + gr + px(3), gy + gr + px(3),
                      fill=glass_c, width=max(1.2, 1.4 * self.s), capstyle="round")

        entry_x0 = sr_x0 + px(24)
        right_pad = px(24) if self.search_query else (px(48) if (sr_x1 - sr_x0) >= px(215) else px(8))
        entry_w = max(px(40), sr_x1 - entry_x0 - right_pad)
        if self._search_has_focus or self.search_query:
            if self._search_win_id is None:
                self._search_win_id = c.create_window(
                    entry_x0, sr_y0 + sr_h // 2, anchor="w",
                    window=self.search_entry, width=entry_w, height=sr_h - px(8),
                )
            else:
                c.coords(self._search_win_id, entry_x0, sr_y0 + sr_h // 2)
                c.itemconfigure(self._search_win_id, width=entry_w, height=sr_h - px(8))
                c.tag_raise(self._search_win_id)
        else:
            if self._search_win_id is not None:
                c.delete(self._search_win_id)
                self._search_win_id = None
            c.create_text(entry_x0 + px(1), sr_y0 + sr_h // 2, anchor="w",
                          text="Search apps…", fill=p.subtle, font=self.f_search, tags="search_ph")
        if not self.search_query and (sr_x1 - sr_x0) >= px(215):
            kc_w, kc_h = px(38), px(17)
            kx0 = sr_x1 - kc_w - px(6)
            ky0 = sr_y0 + (sr_h - kc_h) // 2
            k_img = self._hdr_rr(kc_w, kc_h, px(4), p.keycap, p.keycap_border, bw, bg=p.surface_alt)
            c.create_image(kx0, ky0, anchor="nw", image=k_img)
            c.create_text(kx0 + kc_w // 2, ky0 + kc_h // 2, text="Ctrl+F", fill=p.subtle, font=self.f_key)
        elif self.search_query:
            cx0, cy_c = sr_x1 - px(21), sr_y0 + sr_h // 2
            self._clear_rect = (sr_x1 - px(24), sr_y0 + px(3), sr_x1 - px(3), sr_y0 + sr_h - px(3))
            self._hdr_rects["search_clear"] = self._clear_rect
            hov = self.hover == ("hdr", "search_clear")
            if hov:
                cb = self._hdr_rr(px(18), px(18), px(4), p.chip_hover, None, 0, bg=p.surface_alt)
                c.create_image(cx0 - px(1), cy_c - px(9), anchor="nw", image=cb)
            c.create_text(cx0 + px(8), cy_c, text="×", fill=p.text if hov else p.muted, font=self.f_brand)

        y = cmd_h
        c.create_line(0, y - 1, w, y - 1, fill=p.hairline, width=1)

        # --- Row 2: Category filter chips ---
        if self._has_filter_row():
            fh = px(FILTER_H)
            self._draw_filter_chips(y, fh)
            y += fh
            c.create_line(0, y - 1, w, y - 1, fill=p.hairline, width=1)

        # --- Row 3: Live UtilityBelt telemetry strip ---
        self._telem_y = y
        if self._show_telemetry_strip():
            th = px(TELEM_SLIM_H if self._telem_compact else TELEM_FULL_H)
            self._draw_telemetry_band(y, th)
            y += th
            c.create_line(0, y - 1, w, y - 1, fill=p.hairline, width=1)

        c.configure(width=w, height=y)

    def _paint_hdr_btn(self, key: str, box: tuple[int, int, int, int], *, icon: str, active: bool = False) -> None:
        c, p, px = self.header, self.pal, self.px
        x0, y0, x1, y1 = box
        bw, bh = x1 - x0, y1 - y0
        hov = self.hover == ("hdr", key)
        prs = self.pressed == ("hdr", key)
        if active and not prs:
            fill = blend(p.chip_bg, p.accent, 0.22 if p.dark else 0.14) if hov else blend(p.chip_bg, p.accent, 0.14 if p.dark else 0.10)
            edge = blend(p.chip_border, p.accent, 0.65)
            fg = p.accent if p.dark else p.chip_active_text
        elif prs:
            fill, edge, fg = p.secondary_pressed, p.accent, p.text
        elif hov:
            fill, edge, fg = p.chip_hover, p.tile_hover_border, p.text
        else:
            fill, edge, fg = p.chip_bg, p.chip_border, p.muted
        img = self._hdr_rr(bw, bh, px(6), fill, edge, max(1, round(self.s)), bg=p.surface)
        c.create_image(x0, y0, anchor="nw", image=img)
        cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
        if icon == "theme":
            if p.dark:
                # Crisp sun glyph to switch to light
                r = px(3.5)
                c.create_oval(cx - r, cy - r, cx + r, cy + r, outline=fg, width=max(1.2, 1.3 * self.s))
                for dx, dy in ((0, -6), (0, 6), (-6, 0), (6, 0), (-4, -4), (4, -4), (-4, 4), (4, 4)):
                    c.create_line(cx + px(dx * 0.78), cy + px(dy * 0.78), cx + px(dx), cy + px(dy),
                                  fill=fg, width=max(1.0, 1.1 * self.s))
            else:
                # Crisp crescent moon to switch to dark
                r = px(5)
                c.create_oval(cx - r, cy - r, cx + r, cy + r, fill=fg, outline="")
                c.create_oval(cx - r + px(4), cy - r - px(2), cx + r + px(4), cy + r - px(2),
                              fill=fill, outline="")
        elif icon == "telem":
            # Crisp heartbeat / telemetry waveform polyline
            pts = [
                cx - px(7), cy + px(1),
                cx - px(4), cy + px(1),
                cx - px(2), cy - px(4),
                cx + px(1), cy + px(4),
                cx + px(3), cy - px(2),
                cx + px(5), cy + px(1),
                cx + px(7), cy + px(1),
            ]
            c.create_line(*pts, fill=fg, width=max(1.2, 1.4 * self.s), capstyle="round", joinstyle="round")

    def _paint_vpn_btn(self, box: tuple[int, int, int, int], *, show_label: bool = True) -> None:
        c, p, px = self.header, self.pal, self.px
        x0, y0, x1, y1 = box
        bw, bh = x1 - x0, y1 - y0
        hov = self.hover == ("hdr", "vpn")
        prs = self.pressed == ("hdr", "vpn")
        busy = bool(self._vpn_busy)
        tunnel_on = self._vpn_snap.any_tunnel_on
        mesh_on = bool(self._vpn_snap.active_meshes)
        pop_open = self._vpn_win is not None and self._vpn_win.winfo_exists()

        if busy:
            fill = blend(p.chip_bg, p.warn, 0.20 if p.dark else 0.14)
            edge = blend(p.chip_border, p.warn, 0.72)
            fg = p.warn
            dot_c = p.warn
        elif tunnel_on and not prs:
            mix = (0.24 if hov else 0.16) if p.dark else (0.16 if hov else 0.11)
            fill = blend(p.chip_bg, p.cool, mix)
            edge = blend(p.chip_border, p.cool, 0.78)
            fg = p.cool if p.dark else blend(p.text, p.cool, 0.55)
            dot_c = p.cool
        elif prs:
            fill, edge, fg, dot_c = p.secondary_pressed, p.accent, p.text, (p.cool if tunnel_on else p.subtle)
        elif pop_open:
            fill = blend(p.chip_bg, p.accent, 0.16 if p.dark else 0.10)
            edge = blend(p.chip_border, p.accent, 0.68)
            fg = p.accent if p.dark else p.chip_active_text
            dot_c = p.accent if mesh_on else p.subtle
        elif hov:
            fill, edge, fg = p.chip_hover, p.tile_hover_border, p.text
            dot_c = p.accent if mesh_on else p.subtle
        else:
            fill, edge, fg = p.chip_bg, p.chip_border, p.muted
            dot_c = blend(p.subtle, p.accent, 0.55) if mesh_on else p.subtle

        img = self._hdr_rr(bw, bh, px(6), fill, edge, max(1, round(self.s)), bg=p.surface)
        c.create_image(x0, y0, anchor="nw", image=img)

        cy = (y0 + y1) // 2
        sx = (x0 + px(13)) if show_label else ((x0 + x1) // 2)
        # Crisp geometric shield polygon
        shield = [
            sx, cy - px(6),
            sx + px(5), cy - px(4),
            sx + px(4.5), cy + px(1.5),
            sx, cy + px(6),
            sx - px(4.5), cy + px(1.5),
            sx - px(5), cy - px(4),
        ]
        if tunnel_on:
            c.create_polygon(*shield, fill=blend(fill, fg, 0.30), outline=fg, width=max(1.1, 1.3 * self.s))
        else:
            c.create_polygon(*shield, fill="", outline=fg, width=max(1.1, 1.3 * self.s))
        if show_label:
            c.create_text(sx + px(8), cy, anchor="w", text="VPN", fill=fg, font=self.f_chip)
            dr = px(2.5)
            dx = x1 - px(8)
            c.create_oval(dx - dr, cy - dr, dx + dr, cy + dr, fill=dot_c, outline="")

    def _paint_seg_half(self, key: str, box: tuple[int, int, int, int], label: str, *, active: bool, kind: str) -> None:
        c, p, px = self.header, self.pal, self.px
        x0, y0, x1, y1 = box
        bw, bh = x1 - x0, y1 - y0
        hov = self.hover == ("hdr", key)
        if active:
            fill = p.chip_active_bg if p.dark else "#ffffff"
            edge = blend(p.chip_border, p.accent, 0.55) if p.dark else p.chip_border
            img = self._hdr_rr(bw, bh, px(5), fill, edge, max(1, round(self.s)), bg=p.chip_bg)
            c.create_image(x0, y0, anchor="nw", image=img)
            fg = p.chip_active_text if p.dark else p.text
        elif hov:
            img = self._hdr_rr(bw, bh, px(5), p.chip_hover, None, 0, bg=p.chip_bg)
            c.create_image(x0, y0, anchor="nw", image=img)
            fg = p.text
        else:
            fg = p.muted

        cy = (y0 + y1) // 2
        if label:
            ix = x0 + px(10)
            c.create_text(ix + px(13), cy, anchor="w", text=label, fill=fg, font=self.f_chip)
        else:
            ix = (x0 + x1) // 2 - px(4)
        if kind == "grid":
            s, g = px(3), px(2)
            gy0 = cy - s - g // 2
            for r_i in (0, 1):
                for c_i in (0, 1):
                    rx0 = ix + c_i * (s + g)
                    ry0 = gy0 + r_i * (s + g)
                    c.create_rectangle(rx0, ry0, rx0 + s, ry0 + s, fill=fg, outline="")
        else:
            for off in (-3, 0, 3):
                c.create_line(ix, cy + px(off), ix + px(8), cy + px(off),
                              fill=fg, width=max(1.2, 1.3 * self.s), capstyle="round")

    def _draw_filter_chips(self, y0: int, fh: int) -> None:
        c, p, px = self.header, self.pal, self.px
        pad = px(PAD)
        w = self.view_w
        chip_h = px(23)
        cy0 = y0 + (fh - chip_h) // 2
        gap = px(6)
        bw = max(1, round(self.s))

        # Reserve space on the far right if auto-scale zoom badge is active
        zoom_reserve = 0
        if self.view == "icons" and self.tile_scale < 0.99:
            z_txt = f"{round(self.tile_scale * 100)}% ↺"
            zw = self.f_chip_num.measure(z_txt) + px(14)
            zx1 = w - pad
            zx0 = zx1 - zw
            self._hdr_rects["zoom_reset"] = (zx0, cy0, zx1, cy0 + chip_h)
            hov = self.hover == ("hdr", "zoom_reset")
            zimg = self._hdr_rr(zw, chip_h, px(5), p.chip_hover if hov else p.chip_bg,
                                p.accent if hov else p.chip_border, bw, bg=p.surface)
            c.create_image(zx0, cy0, anchor="nw", image=zimg)
            c.create_text((zx0 + zx1) // 2, cy0 + chip_h // 2, text=z_txt,
                          fill=p.accent if hov else p.muted, font=self.f_chip_num)
            zoom_reserve = zw + px(8)

        max_x = w - pad - zoom_reserve
        groups = self._group_order()
        g_counts = self._group_counts()
        run_n = self._running_count()

        # Build chip descriptors: (filter_id, full_label, count_str, dot_color_or_None, reserve_2dig)
        raw_chips: list[tuple[str, str, str, Optional[str], bool]] = [
            ("all", "All", str(len(self.unfiltered_apps)), None, False),
            ("running", "Running", str(run_n), p.running if run_n > 0 else p.subtle, True),
        ]
        for g in groups:
            raw_chips.append((g, g, str(g_counts.get(g, 0)), category_accent(g, p.dark), False))

        def measure_chips(compact_lbl: bool) -> list[tuple[str, str, str, Optional[str], int, int]]:
            measured = []
            for fid, lbl, cnt, dot_c, fixed_cnt in raw_chips:
                shown = _short_chip_label(lbl, compact_lbl) if fid not in ("all", "running") else lbl
                lw = self.f_chip.measure(shown)
                cw_num = self.f_chip_num.measure("00" if fixed_cnt else cnt)
                dot_w = px(11) if dot_c else 0
                cw = px(9) + dot_w + lw + px(6) + cw_num + px(9)
                measured.append((fid, shown, cnt, dot_c, cw, cw_num))
            return measured

        chips = measure_chips(False)
        total_w = sum(item[4] for item in chips) + max(0, len(chips) - 1) * gap
        if pad + total_w > max_x:
            chips = measure_chips(True)

        x = pad
        for fid, shown, cnt, dot_c, cw, cw_num in chips:
            if x + cw > max_x and fid != "all":
                break
            key = f"flt:{fid}"
            box = (x, cy0, x + cw, cy0 + chip_h)
            self._hdr_rects[key] = box
            active = self.active_filter == fid
            hov = self.hover == ("hdr", key)
            acc = p.running if fid == "running" else (category_accent(fid, p.dark) if fid != "all" else p.accent)

            if active:
                fill = blend(p.surface, acc, 0.18 if p.dark else 0.13)
                edge = blend(p.chip_border, acc, 0.85)
                txt_c = p.text if p.dark else blend(p.text, acc, 0.45)
                num_c = acc
            elif hov:
                fill = p.chip_hover
                edge = blend(p.chip_border, acc, 0.45)
                txt_c = p.text
                num_c = p.muted
            else:
                fill = p.chip_bg
                edge = p.chip_border
                txt_c = p.muted
                num_c = p.subtle

            img = self._hdr_rr(cw, chip_h, px(5), fill, edge, bw, bg=p.surface)
            c.create_image(x, cy0, anchor="nw", image=img)
            tx = x + px(9)
            cy = cy0 + chip_h // 2
            if dot_c:
                dr = px(3)
                c.create_oval(tx, cy - dr, tx + dr * 2, cy + dr, fill=dot_c, outline="")
                tx += px(11)
            c.create_text(tx, cy, anchor="w", text=shown, fill=txt_c, font=self.f_chip)
            c.create_text(x + cw - px(9), cy, anchor="e", text=cnt, fill=num_c, font=self.f_chip_num)
            x += cw + gap

    def _temp_color(self, temp_c: Optional[float], load_pct: Optional[float] = None) -> str:
        p = self.pal
        if temp_c is not None:
            if temp_c >= 88.0:
                return p.hot
            if temp_c >= 75.0:
                return p.warn
            return p.cool
        if load_pct is not None:
            if load_pct >= 92.0:
                return p.hot
            if load_pct >= 80.0:
                return p.warn
            return p.text
        return p.muted

    def _draw_sparkline(self, x0: int, y0: int, w: int, h: int, data: tuple[float, ...],
                        stroke: str, fill_bg: str, tag: str = "telem") -> None:
        if w < 14 or h < 6:
            return
        c = self.header
        # Subtle baseline track
        c.create_line(x0, y0 + h, x0 + w, y0 + h, fill=self.pal.hairline, width=1, tags=tag)
        if not data:
            return
        pts_data = data if len(data) >= 2 else (data[0], data[0])
        n = len(pts_data)
        cap = max(n, telemetry.HISTORY_LEN)
        step = w / max(1, cap - 1)
        start_x = x0 + (cap - n) * step
        line_pts: list[float] = []
        for idx, val in enumerate(pts_data):
            clamped = max(0.0, min(100.0, val))
            px_x = start_x + idx * step
            px_y = y0 + h - (clamped / 100.0) * (h - 1)
            line_pts.extend((px_x, px_y))
        poly = [start_x, y0 + h, *line_pts, start_x + (n - 1) * step, y0 + h]
        area = blend(fill_bg, stroke, 0.18 if self.pal.dark else 0.14)
        c.create_polygon(*poly, fill=area, outline="", tags=tag)
        c.create_line(*line_pts, fill=stroke, width=max(1.2, 1.3 * self.s),
                      joinstyle="round", capstyle="round", tags=tag)

    def _draw_micro_bar(self, x0: int, y0: int, w: int, h: int, pct: Optional[float],
                        colour: str, tag: str = "telem") -> None:
        if w < 10:
            return
        c = self.header
        c.create_rectangle(x0, y0, x0 + w, y0 + h, fill=self.pal.hairline, outline="", tags=tag)
        if pct is not None:
            fw = max(2, round(w * max(0.0, min(100.0, pct)) / 100.0))
            c.create_rectangle(x0, y0, x0 + fw, y0 + h, fill=colour, outline="", tags=tag)

    def _draw_telemetry_band(self, y0: int, band_h: int) -> None:
        c, p, px = self.header, self.pal, self.px
        c.delete("telem")
        self._telem_images.clear()
        self._hdr_rects.pop("utilitybelt", None)
        snap = self._telem_snap
        pad = px(PAD)
        bx0, bx1 = pad, self.view_w - pad
        bw = bx1 - bx0
        if bw < px(160):
            return
        has_ub = self._find_utilitybelt() is not None
        bdr = max(1, round(self.s))

        if self._telem_compact:
            # Slim single-line bar for compressed window heights
            iy0 = y0 + px(4)
            ih = band_h - px(8)
            img = self._hdr_rr(bw, ih, px(5), p.surface_alt, p.hairline, bdr, bg=p.surface, bucket=self._telem_images)
            c.create_image(bx0, iy0, anchor="nw", image=img, tags="telem")
            cy = iy0 + ih // 2
            x = bx0 + px(10)

            right_limit = bx1 - px(8)
            if has_ub and bw >= px(420):
                ub_w = px(82)
                ub_box = (bx1 - ub_w - px(3), iy0 + px(2), bx1 - px(3), iy0 + ih - px(2))
                self._hdr_rects["utilitybelt"] = ub_box
                hov = self.hover == ("hdr", "utilitybelt")
                c.create_text((ub_box[0] + ub_box[2]) // 2, cy, text="UtilityBelt ↗",
                              fill=p.accent if hov else p.muted, font=self.f_telem_lbl, tags="telem")
                c.create_line(ub_box[0] - px(2), iy0 + px(4), ub_box[0] - px(2), iy0 + ih - px(4),
                              fill=p.hairline, tags="telem")
                right_limit = ub_box[0] - px(10)

            def add_inline(lbl: str, val: str, colour: str) -> None:
                nonlocal x
                seg_w = self.f_telem_lbl.measure(lbl) + px(5) + self.f_telem_sub.measure(val) + px(18)
                if x + seg_w - px(12) > right_limit:
                    return
                if x > bx0 + px(12):
                    c.create_line(x - px(9), iy0 + px(5), x - px(9), iy0 + ih - px(5),
                                  fill=p.hairline, tags="telem")
                c.create_text(x, cy, anchor="w", text=lbl, fill=p.muted, font=self.f_telem_lbl, tags="telem")
                x += self.f_telem_lbl.measure(lbl) + px(5)
                c.create_text(x, cy, anchor="w", text=val, fill=colour, font=self.f_telem_sub, tags="telem")
                x += self.f_telem_sub.measure(val) + px(18)

            cpu_p = f"{snap.cpu_pct:3.0f}%" if snap.cpu_pct is not None else " --%"
            cpu_t = f" · {snap.cpu_temp_c:.0f}°C" if snap.cpu_temp_c is not None else ""
            add_inline("CPU", cpu_p + cpu_t, self._temp_color(snap.cpu_temp_c, snap.cpu_pct))

            if snap.gpu_short or snap.gpu_pct is not None:
                gp = f"{snap.gpu_pct:3.0f}%" if snap.gpu_pct is not None else " --%"
                gt = f" · {snap.gpu_temp_c:.0f}°C" if snap.gpu_temp_c is not None else ""
                gw = f" · {snap.gpu_watts:.0f}W" if snap.gpu_watts is not None else ""
                add_inline(snap.gpu_short or "GPU", gp + gt + gw, self._temp_color(snap.gpu_temp_c, snap.gpu_pct))

            rp = f"{snap.ram_pct:2.0f}%" if snap.ram_pct is not None else "--%"
            add_inline("RAM", rp, p.hot if (snap.ram_pct or 0) >= 92 else p.warn if (snap.ram_pct or 0) >= 82 else p.text)

            if snap.disks:
                d_parts = [f"{drv} {free:.0f}G" for drv, free, _ in snap.disks[:2]]
                low_free = min(free for _, free, _ in snap.disks[:2])
                dc = p.hot if low_free < 12 else p.warn if low_free < 28 else p.muted
                add_inline("FREE", "  ".join(d_parts), dc)
            return

        # Full modern metric strip (fixed height, proportional cells, mini sparklines)
        iy0 = y0 + px(5)
        ih = band_h - px(10)
        card_img = self._hdr_rr(bw, ih, px(6), p.surface_alt, p.hairline, bdr, bg=p.surface, bucket=self._telem_images)
        c.create_image(bx0, iy0, anchor="nw", image=card_img, tags="telem")

        # Far-right UtilityBelt launcher button
        action_w = 0
        if has_ub and bw >= px(480):
            action_w = px(94)
            ax0 = bx1 - action_w
            c.create_line(ax0, iy0 + px(7), ax0, iy0 + ih - px(7), fill=p.hairline, tags="telem")
            ub_box = (ax0 + px(4), iy0 + px(4), bx1 - px(4), iy0 + ih - px(4))
            self._hdr_rects["utilitybelt"] = ub_box
            hov = self.hover == ("hdr", "utilitybelt")
            prs = self.pressed == ("hdr", "utilitybelt")
            if hov or prs:
                bg_b = p.secondary_pressed if prs else p.chip_hover
                bimg = self._hdr_rr(ub_box[2] - ub_box[0], ub_box[3] - ub_box[1], px(4), bg_b, None, 0,
                                    bg=p.surface_alt, bucket=self._telem_images)
                c.create_image(ub_box[0], ub_box[1], anchor="nw", image=bimg, tags="telem")
            cx_u = (ub_box[0] + ub_box[2]) // 2
            c.create_text(cx_u, iy0 + int(ih * 0.37), text="UtilityBelt ↗",
                          fill=p.accent if hov else p.text, font=self.f_telem_lbl, tags="telem")
            src_txt = "● LHM LIVE" if snap.source == "lhm" else ("● SYS" if snap.source == "sys" else "● INIT…")
            src_col = p.cool if snap.source == "lhm" else p.subtle
            c.create_text(cx_u, iy0 + int(ih * 0.69), text=src_txt, fill=src_col, font=self.f_telem_sub, tags="telem")

        metrics_w = bw - action_w
        # Decide visible columns cleanly by width (weights sum to 1.0)
        cols_spec: list[tuple[str, float]]
        if metrics_w >= px(600):
            cols_spec = [("cpu", 0.27), ("gpu", 0.30), ("ram", 0.22), ("disk", 0.21)]
        elif metrics_w >= px(420):
            cols_spec = [("cpu", 0.34), ("gpu", 0.38), ("ram", 0.28)]
        elif metrics_w >= px(280):
            cols_spec = [("cpu", 0.52), ("ram", 0.48)]
        else:
            cols_spec = [("cpu", 1.0)]

        cur_x = bx0
        top_y = iy0 + px(11)
        bot_y = iy0 + ih - px(12)
        cp = px(11)
        for idx, (kind, wt) in enumerate(cols_spec):
            cw = (bx0 + metrics_w - cur_x) if idx == len(cols_spec) - 1 else round(metrics_w * wt)
            if idx > 0:
                c.create_line(cur_x, iy0 + px(7), cur_x, iy0 + ih - px(7), fill=p.hairline, tags="telem")
            x_l = cur_x + cp
            x_r = cur_x + cw - cp

            if kind == "cpu":
                lbl = f"CPU · {snap.cpu_short}" if (snap.cpu_short and snap.cpu_short != "CPU" and cw >= px(165)) else "CPU"
                c.create_text(x_l, top_y, anchor="w", text=lbl, fill=p.muted, font=self.f_telem_lbl, tags="telem")
                meta_parts = []
                if snap.cpu_temp_c is not None:
                    meta_parts.append(f"{snap.cpu_temp_c:2.0f}°C")
                if snap.cpu_watts is not None and cw >= px(140):
                    meta_parts.append(f"{snap.cpu_watts:2.0f}W")
                tc = self._temp_color(snap.cpu_temp_c, snap.cpu_pct)
                c.create_text(x_r, top_y, anchor="e", text=" ".join(meta_parts) or "—",
                              fill=tc if meta_parts else p.subtle, font=self.f_telem_sub, tags="telem")
                val_txt = f"{snap.cpu_pct:3.0f}%" if snap.cpu_pct is not None else " --%"
                c.create_text(x_l, bot_y, anchor="w", text=val_txt, fill=p.text, font=self.f_telem_val, tags="telem")
                sp_x = x_l + self.f_telem_val.measure("100%") + px(8)
                self._draw_sparkline(sp_x, bot_y - px(6), x_r - sp_x, px(12), snap.cpu_hist,
                                     p.accent if tc == p.cool else tc, p.surface_alt)

            elif kind == "gpu":
                glbl = snap.gpu_short or "GPU"
                c.create_text(x_l, top_y, anchor="w", text=self._fit(glbl, self.f_telem_lbl, cw // 2),
                              fill=p.muted, font=self.f_telem_lbl, tags="telem")
                if snap.source == "sys" and snap.gpu_pct is None:
                    c.create_text(x_r, top_y, anchor="e", text="LHM offline", fill=p.subtle,
                                  font=self.f_telem_sub, tags="telem")
                    c.create_text(x_l, bot_y, anchor="w", text=" --%", fill=p.subtle,
                                  font=self.f_telem_val, tags="telem")
                else:
                    gmeta = []
                    if snap.gpu_temp_c is not None:
                        gmeta.append(f"{snap.gpu_temp_c:2.0f}°C")
                    if snap.gpu_watts is not None and cw >= px(155):
                        gmeta.append(f"{snap.gpu_watts:2.0f}W")
                    gtc = self._temp_color(snap.gpu_temp_c, snap.gpu_pct)
                    c.create_text(x_r, top_y, anchor="e", text=" ".join(gmeta) or "—",
                                  fill=gtc if gmeta else p.subtle, font=self.f_telem_sub, tags="telem")
                    gval = f"{snap.gpu_pct:3.0f}%" if snap.gpu_pct is not None else " --%"
                    c.create_text(x_l, bot_y, anchor="w", text=gval, fill=p.text, font=self.f_telem_val, tags="telem")
                    vr_reserve = 0
                    if (snap.gpu_vram_used_gb is not None and snap.gpu_vram_total_gb
                            and cw >= px(198)):
                        vtxt = f"{snap.gpu_vram_used_gb:.1f}/{snap.gpu_vram_total_gb:.0f}G"
                        c.create_text(x_r, bot_y, anchor="e", text=vtxt, fill=p.subtle,
                                      font=self.f_telem_sub, tags="telem")
                        vr_reserve = self.f_telem_sub.measure("16.0/16G") + px(6)
                    sp_x = x_l + self.f_telem_val.measure("100%") + px(8)
                    self._draw_sparkline(sp_x, bot_y - px(6), x_r - vr_reserve - sp_x, px(12),
                                         snap.gpu_hist, p.cool if gtc == p.cool else gtc, p.surface_alt)

            elif kind == "ram":
                c.create_text(x_l, top_y, anchor="w", text="RAM", fill=p.muted, font=self.f_telem_lbl, tags="telem")
                if snap.ram_used_gb is not None and snap.ram_total_gb:
                    rt = f"{snap.ram_used_gb:4.1f}/{snap.ram_total_gb:.0f}G"
                else:
                    rt = "—"
                c.create_text(x_r, top_y, anchor="e", text=rt, fill=p.muted, font=self.f_telem_sub, tags="telem")
                rp = snap.ram_pct
                rc = p.hot if (rp or 0) >= 92 else p.warn if (rp or 0) >= 82 else p.accent
                rval = f"{rp:3.0f}%" if rp is not None else " --%"
                c.create_text(x_l, bot_y, anchor="w", text=rval, fill=p.text, font=self.f_telem_val, tags="telem")
                bx_m = x_l + self.f_telem_val.measure("100%") + px(8)
                self._draw_micro_bar(bx_m, bot_y - px(2), x_r - bx_m, px(4), rp, rc)

            elif kind == "disk":
                disks = snap.disks[:2]
                if not disks:
                    c.create_text(x_l, top_y, anchor="w", text="DISK", fill=p.muted, font=self.f_telem_lbl, tags="telem")
                    c.create_text(x_l, bot_y, anchor="w", text="—", fill=p.subtle, font=self.f_telem_sub, tags="telem")
                else:
                    row_ys = (top_y, bot_y) if len(disks) > 1 else ((top_y + bot_y) // 2,)
                    for (drv, free_gb, tot_gb), ry in zip(disks, row_ys):
                        used_pct = ((tot_gb - free_gb) / tot_gb * 100.0) if tot_gb > 0 else 0.0
                        dc = p.hot if free_gb < 12 else p.warn if free_gb < 28 else p.cool
                        c.create_text(x_l, ry, anchor="w", text=drv, fill=p.muted, font=self.f_telem_lbl, tags="telem")
                        ftxt = f"{free_gb:4.0f}G" if free_gb < 1000 else f"{free_gb / 1024:.1f}T"
                        c.create_text(x_r, ry, anchor="e", text=ftxt, fill=dc if free_gb < 28 else p.text,
                                      font=self.f_telem_sub, tags="telem")
                        ml = x_l + self.f_telem_lbl.measure("G:") + px(6)
                        mr = x_r - self.f_telem_sub.measure("9999G") - px(5)
                        self._draw_micro_bar(ml, ry - px(2), mr - ml, px(4), used_pct, dc)

            cur_x += cw

    # ------------------------------------------------------------------ drawing rows / tiles
    def _draw_rows(self) -> None:
        if self.view == "icons":
            self._draw_icons()
        else:
            self._draw_cards()

    def _draw_empty_state(self, message: str, show_reset: bool = False) -> None:
        c, p, px = self.list, self.pal, self.px
        self._reset_rect = None
        cy = max(px(84), self._visible_list_height() // 2 - px(8))
        c.create_text(self.view_w // 2, cy, text=message, fill=p.muted, font=self.f_status, justify="center")
        if show_reset:
            rw, rh = px(102), px(26)
            rx0 = (self.view_w - rw) // 2
            ry0 = cy + px(18)
            self._reset_rect = (rx0, ry0, rx0 + rw, ry0 + rh)
            hov = self.hover == ("reset",)
            img = self._photo(gfx.rounded_rect_png(
                rw, rh, px(6), gfx.hex_to_rgb(p.chip_hover if hov else p.chip_bg),
                gfx.hex_to_rgb(p.window), gfx.hex_to_rgb(p.accent if hov else p.chip_border),
                max(1, round(self.s)),
            ))
            self._keep.append(img)
            c.create_image(rx0, ry0, anchor="nw", image=img)
            c.create_text(rx0 + rw // 2, ry0 + rh // 2, text="Reset filters",
                          fill=p.accent if hov else p.text, font=self.f_chip)

    def _draw_icons(self) -> None:
        c, p, px = self.list, self.pal, self.px
        c.delete("all")
        self._keep.clear()
        self._section_rects.clear()
        self._section_run_items.clear()
        self._reset_rect = None
        self._drawn = True
        c.configure(bg=p.window)
        self._compute_layout()
        sc = self.tile_scale
        target_key = (p.name, self.view, self.card_w, self.view_w, round(sc, 3), len(self.hidden_apps) > 0)
        if target_key != getattr(self, "_images_for", None):
            self._build_images()

        inner_w = max(px(120), self.view_w - 2 * px(PAD))
        sections = self._sections()
        cols, tw, th, gap_x, gap_y, sh, sgt, sgb, _ = self._grid_metrics(sc, inner_w, sections)
        self.cols, self.card_w, self.tile_h = cols, tw, th

        well_sz = max(px(28), round(px(SQUIRCLE) * sc))
        art_sz = max(px(18), round(px(TILE_ART) * sc))
        lbl_font = self._tile_font(sc)
        stop_font = self.f_stop_sm
        max_lines = 1 if sc <= 0.60 else 2
        mw_sm, mw_lg, mh = self._menu_dims
        dot_sz = self._tile_dot_sz
        pad_x = px(PAD)
        pad_top = max(px(8), round(px(12) * sc))
        pad_bot = max(px(8), round(px(12) * sc))
        self.rows = [_Row(y=0) for _ in self.apps]

        if not self.apps:
            self._content_h = max(self._visible_list_height(), 2 * px(PAD) + th)
            if self.search_query.strip():
                self._draw_empty_state(f'No apps match "{self.search_query.strip()}"  ·  press Esc to clear', show_reset=True)
            elif self.active_filter == "running":
                self._draw_empty_state("No tracked apps are running right now.", show_reset=True)
            elif self.active_filter != "all":
                self._draw_empty_state(f"No apps in {self.active_filter}.", show_reset=True)
            else:
                empty_msg = ("All apps are in the Drawer — click Drawer below to restore."
                             if self.hidden_apps else "No apps yet — click + Add app or Edit list.")
                self._draw_empty_state(empty_msg, show_reset=False)
        else:
            y = pad_top
            searching = bool(self.search_query.strip())
            for s_idx, (header, indices) in enumerate(sections):
                cat_acc = category_accent(header or "", p.dark)
                collapsed = bool(header and header in self._collapsed_groups and not searching)
                if header is not None:
                    if s_idx > 0:
                        y += sgt
                    cy_h = y + sh // 2
                    # Left vertical category accent pill
                    bar_w = max(2, px(3))
                    bar_h = max(px(9), int(sh * 0.52))
                    c.create_rectangle(pad_x, cy_h - bar_h // 2, pad_x + bar_w, cy_h + bar_h // 2,
                                       fill=cat_acc, outline="")
                    # Uppercase section label (kept as exact text item for readability & tests)
                    tx = pad_x + bar_w + px(8)
                    label_txt = header.upper()
                    tid = c.create_text(tx, cy_h, anchor="w", text=label_txt,
                                        fill=p.section_text, font=self.f_section)
                    bbox = c.bbox(tid)
                    nx = (bbox[2] + px(7)) if bbox else (tx + px(80))
                    # Count badge
                    cnt_id = c.create_text(nx, cy_h, anchor="w", text=str(len(indices)),
                                           fill=p.subtle, font=self.f_chip_num)
                    cb = c.bbox(cnt_id)
                    nx = (cb[2] + px(10)) if cb else (nx + px(18))
                    # Fixed right-side slot: optional live 'N active' + collapse chevron (zero hairline shift)
                    chev_x = self.view_w - pad_x - px(4)
                    c.create_text(chev_x, cy_h, anchor="e", text="▸" if collapsed else "▾",
                                  fill=p.subtle, font=self.f_key)
                    run_g = sum(1 for idx_i in indices if idx_i < len(self.states) and self.states[idx_i] is True)
                    run_txt = f"● {run_g} active" if run_g > 0 else ""
                    r_id = c.create_text(chev_x - px(14), cy_h, anchor="e", text=run_txt,
                                         fill=p.running, font=self.f_chip_num)
                    self._section_run_items[header] = (r_id, list(indices))
                    slot_w = self.f_chip_num.measure("● 12 active") + px(22)
                    line_x1 = chev_x - slot_w
                    if line_x1 > nx + px(12):
                        c.create_line(nx, cy_h, line_x1, cy_h, fill=p.section_line, width=1)
                    self._section_rects.append((header, (pad_x, y, self.view_w - pad_x, y + sh)))
                    y += sh
                    if collapsed:
                        for app_idx in indices:
                            self.rows[app_idx] = _Row(y=-9999, x=-9999, w=0, h=0, accent=cat_acc)
                        continue
                    y += sgb

                well_top = max(px(5), round(px(8) * sc))
                lbl_gap = max(px(2), round(px(4) * sc))
                for pos, app_idx in enumerate(indices):
                    app = self.apps[app_idx]
                    line, col = divmod(pos, self.cols)
                    x0 = pad_x + col * (tw + gap_x)
                    y0 = y + line * (th + gap_y)
                    sx = x0 + (tw - well_sz) // 2
                    sy = y0 + well_top
                    acc = category_accent(getattr(app, "group", "") or header or "", p.dark)

                    row = _Row(y=y0, x=x0, w=tw, h=th, sx=sx, sy=sy, well_sz=well_sz, accent=acc)
                    row.bg = c.create_image(x0, y0, anchor="nw",
                                            image=self._tile_card_image(tw, th, "idle", acc))
                    row.well_id = c.create_image(sx, sy, anchor="nw",
                                                 image=self._well_image(well_sz, acc, False, False))

                    art = self._tile_art_image(app, art_sz)
                    c.create_image(sx + well_sz // 2, sy + well_sz // 2, anchor="center", image=art)

                    row.has_menu = bool(getattr(app, "menu", ()))
                    if row.has_menu:
                        show_cnt = sc >= 0.78 and len(app.menu) > 0
                        mw = mw_lg if show_cnt else mw_sm
                        row.menu_w = mw
                        mx, my = x0 + px(5), y0 + px(5)
                        bkey = "menu_badge_wide" if show_cnt else "menu_badge"
                        row.menu_img = c.create_image(mx, my, anchor="nw", image=self._images[bkey])
                        mtxt = f"▾{len(app.menu)}" if show_cnt else "▾"
                        row.menu_txt = c.create_text(mx + mw // 2, my + mh // 2, text=mtxt,
                                                     fill=p.muted, font=self.f_key)
                    elif app_idx < 9 and sc >= 0.80:
                        c.create_text(x0 + px(7), y0 + px(6), anchor="nw", text=str(app_idx + 1),
                                      fill=p.subtle, font=self.f_key)

                    row.detectable = procs.matcher_for(app) is not None
                    dot_x = x0 + tw - dot_sz - px(6)
                    dot_y = y0 + px(6)
                    row.dot_x = dot_x
                    row.dot = c.create_image(dot_x, dot_y, anchor="nw", image=self._images["tile_dot"], state="hidden")

                    # Zero-shift Stop pill anchored at top-right (replaces the green running dot on hover)
                    tsw_i, tsh_i = self._tile_stop_size["idle"]
                    spad = max(px(3), round(px(4) * sc))
                    stop_cx = x0 + tw - spad - tsw_i // 2
                    stop_cy = y0 + spad + tsh_i // 2
                    row.stop_img = c.create_image(stop_cx, stop_cy, anchor="center",
                                                  image=self._images["tile_stop"], state="hidden")
                    row.stop_txt = c.create_text(stop_cx, stop_cy, text="Stop",
                                                 fill=p.text, font=stop_font, justify="center", state="hidden")

                    label = self._fit_tile_label(app.display_name, tw - px(10), lbl_font, max_lines=max_lines)
                    row.label_id = c.create_text(
                        x0 + tw // 2, sy + well_sz + lbl_gap, anchor="n",
                        text=label, fill=p.text, font=lbl_font, justify="center",
                    )
                    row.sub = c.create_text(0, 0, anchor="nw", text="", fill=p.muted, font=self.f_sub, state="hidden")
                    row.sub_w = tw
                    self.rows[app_idx] = row

                n_lines = max(1, -(-len(indices) // self.cols))
                y += n_lines * th + (n_lines - 1) * gap_y
            self._content_h = y + pad_bot

        total = self._content_height()
        view = self._visible_list_height()
        c.configure(width=self.view_w, height=view, scrollregion=(0, 0, self.view_w, total),
                    yscrollincrement=px(26))
        if total <= view:
            c.yview_moveto(0.0)
        self._apply_states()
        self._draw_scrollbar()

    def _draw_cards(self) -> None:
        c, p, px = self.list, self.pal, self.px
        c.delete("all")
        self._keep.clear()
        self._section_rects.clear()
        self._section_run_items.clear()
        self._reset_rect = None
        self.rows = []
        self._content_h = 0
        self._drawn = True
        c.configure(bg=p.window)
        self._compute_layout()
        target_key = (p.name, self.view, self.card_w, self.view_w, round(self.tile_scale, 3), len(self.hidden_apps) > 0)
        if target_key != getattr(self, "_images_for", None):
            self._build_images()
        rw, rh = self.card_w, px(ROW_H)

        if not self.apps:
            if self.search_query.strip():
                self._draw_empty_state(f'No apps match "{self.search_query.strip()}"  ·  press Esc to clear', show_reset=True)
            elif self.active_filter == "running":
                self._draw_empty_state("No tracked apps are running right now.", show_reset=True)
            else:
                c.create_text(self.view_w // 2, px(PAD) + rh // 2, text="No apps yet - click Edit list.",
                              fill=p.muted, font=self.f_status)
        for i, app in enumerate(self.apps):
            line, col = divmod(i, self.cols)
            x0 = px(PAD) + col * (rw + px(GAP))
            y = px(PAD) + line * (rh + px(GAP))
            acc = category_accent(getattr(app, "group", ""), p.dark)
            row = _Row(y=y, x=x0, w=rw, h=rh, accent=acc)
            row.bg = c.create_image(x0, y, anchor="nw", image=self._images["row"])

            # Subtle left category indicator bar inside each row when grouped
            if getattr(app, "group", "").strip():
                c.create_rectangle(x0 + px(1), y + px(13), x0 + px(4), y + rh - px(13),
                                   fill=acc, outline="")

            icon_x, icon_y = x0 + px(12), y + (rh - px(ICON)) // 2
            explicit_motif = icons.parse_glyph_spec(app.icon)
            if explicit_motif is not None:
                glyph_img = self._photo(icons.render_glyph_png(explicit_motif, px(ICON) - px(4), app.display_name))
                self._keep.append(glyph_img)
                c.create_image(icon_x, icon_y, anchor="nw", image=self._well_image(px(ICON), acc, False, False))
                c.create_image(icon_x + px(ICON) // 2, icon_y + px(ICON) // 2, anchor="center", image=glyph_img)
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
        view = self._visible_list_height()
        c.configure(width=self.view_w, height=view, scrollregion=(0, 0, self.view_w, total),
                    yscrollincrement=px(26))
        if total <= view:
            c.yview_moveto(0.0)
        self._apply_states()
        self._draw_scrollbar()

    def _draw_scrollbar(self) -> None:
        """Sleek custom floating scrollbar — visible ONLY when content overflows the canvas."""
        c, p, px = self.list, self.pal, self.px
        c.delete("sbar")
        self._scroll_thumb_rect = None
        total = self._content_height()
        try:
            view = max(1, int(self.list.winfo_height()) if self.list.winfo_ismapped() else int(self.list.cget("height")))
        except (tk.TclError, ValueError):
            view = self._visible_list_height()
        if total <= view + 2:
            return
        top_f, bot_f = c.yview()
        vis_top = c.canvasy(0)
        pad_v = px(4)
        track_h = max(px(20), view - 2 * pad_v)
        sw = px(SCROLLBAR_W)
        tx1 = self.view_w - px(4)
        tx0 = tx1 - sw
        thumb_h = max(px(26), round(track_h * (bot_f - top_f)))
        max_off = max(1, track_h - thumb_h)
        frac = top_f / max(0.0001, 1.0 - (bot_f - top_f))
        ty0 = vis_top + pad_v + round(max_off * max(0.0, min(1.0, frac)))
        ty1 = ty0 + thumb_h
        active = self._scroll_drag is not None or self.hover == ("sbar",)
        col = p.scroll_thumb_hover if active else p.scroll_thumb
        c.create_rectangle(tx0, ty0, tx1, ty1, fill=col, outline="", tags="sbar")
        self._scroll_thumb_rect = (tx0 - px(4), int(ty0), tx1 + px(4), int(ty1))

    # ------------------------------------------------------------------ subtitles & state painting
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
            if row.w <= 0:
                continue
            text, colour = self._subtitle(i)
            if row.sub:
                self.list.itemconfigure(row.sub, text=self._fit(text, self.f_sub, row.sub_w), fill=colour)
            self._paint_row(i)
            self._paint_stop(i)
            self._paint_menu_badge(i)
        if self.view == "icons" and self._section_run_items:
            for item_id, idxs in self._section_run_items.values():
                run_g = sum(1 for k in idxs if k < len(self.states) and self.states[k] is True)
                self.list.itemconfigure(item_id, text=f"● {run_g} active" if run_g > 0 else "")
        if self.armed is not None and not self._can_stop(self.armed):
            self.disarm()

    def _tile_hovered(self, i: int) -> bool:
        return bool(self.hover and len(self.hover) >= 2 and self.hover[0] in ("row", "stop", "menu") and self.hover[1] == i)

    def _paint_row(self, i: int) -> None:
        if i >= len(self.rows) or self.rows[i].w <= 0:
            return
        row = self.rows[i]
        running = i < len(self.states) and self.states[i] is True
        if self.view == "icons":
            pressed = self.pressed == ("row", i)
            hover = self._tile_hovered(i)
            focus = self.cursor == i
            if pressed:
                state = "pressed"
            elif focus and hover:
                state = "focus_hover"
            elif focus:
                state = "focus"
            elif running and hover:
                state = "running_hover"
            elif running:
                state = "running"
            elif hover:
                state = "hover"
            else:
                state = "idle"
            self.list.itemconfigure(row.bg, image=self._tile_card_image(row.w, row.h, state, row.accent))
            if row.well_id:
                self.list.itemconfigure(row.well_id, image=self._well_image(row.well_sz, row.accent, running, hover))
            return

        pressed, hover = self.pressed == ("row", i), self.hover == ("row", i)
        focus = self.cursor == i
        if pressed:
            key = "row_pressed"
        elif focus and hover:
            key = "row_focus_hover"
        elif focus:
            key = "row_focus"
        elif running and hover:
            key = "row_running_hover"
        elif running:
            key = "row_running"
        elif hover:
            key = "row_hover"
        else:
            key = "row"
        self.list.itemconfigure(row.bg, image=self._images[key])

    def _paint_menu_badge(self, i: int) -> None:
        if i >= len(self.rows) or self.view != "icons":
            return
        row = self.rows[i]
        if not row.has_menu or not row.menu_img or row.w <= 0:
            return
        active = self.hover == ("menu", i) or self.pressed == ("menu", i)
        wide = row.menu_w == self._menu_dims[1]
        base = "menu_badge_wide" if wide else "menu_badge"
        self.list.itemconfigure(row.menu_img, image=self._images[f"{base}_hover" if active else base])
        self.list.itemconfigure(row.menu_txt, fill=self.pal.accent if active else self.pal.muted)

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
        mx, my = row.x + self.px(5), row.y + self.px(5)
        return mx, my, mx + row.menu_w, my + self._menu_dims[2]

    def _stop_box(self, i: int) -> tuple[int, int, int, int]:
        row = self.rows[i]
        mode = self._stop_mode(i)
        if self.view == "icons":
            w, h = self._tile_stop_size[mode]
            spad = max(self.px(3), round(self.px(4) * self.tile_scale))
            x1 = row.x + row.w - spad
            x0 = max(row.x + spad, x1 - w)
            y0 = row.y + spad
            return x0, y0, x1, y0 + h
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
        if i >= len(self.rows) or self.rows[i].w <= 0:
            return
        row, c, p = self.rows[i], self.list, self.pal
        if not self._can_stop(i):
            for item in (row.stop_img, row.stop_txt, row.dot):
                if item:
                    c.itemconfigure(item, state="hidden")
            return
        mode = self._stop_mode(i)
        tag = "_pressed" if self.pressed == ("stop", i) else "_hover" if self.hover == ("stop", i) else ""

        if self.view == "icons":
            visible = self._stop_visible_in_icons(i)
            c.itemconfigure(row.dot, state="hidden" if visible else "normal")
            if not visible:
                c.itemconfigure(row.stop_img, state="hidden")
                c.itemconfigure(row.stop_txt, state="hidden")
                return
            if mode == "idle":
                key, label, colour = "tile_stop" + tag, "Stop", (p.hot if (tag and p.dark) else p.danger if tag else p.text)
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

    # ------------------------------------------------------------------ drawing the footer bar
    def _draw_bar(self) -> None:
        c, p, px = self.bar, self.pal, self.px
        c.delete("all")
        c.configure(bg=p.surface)
        target_key = (p.name, self.view, self.card_w, self.view_w, round(self.tile_scale, 3), len(self.hidden_apps) > 0)
        if target_key != getattr(self, "_images_for", None):
            self._build_images()

        c.create_line(0, 0, self.view_w, 0, fill=p.hairline, width=1)
        x0, y0 = px(PAD), px(BAR_PAD)
        bh = px(BTN_H)
        single = self._bar_is_single_row()
        add_w, edit_w, drawer_w = self._btn_w["add"], self._btn_w["edit"], self._btn_w.get("drawer", 0)
        gap = px(6)
        self._btn_rects = {
            "add": (x0, y0, x0 + add_w, y0 + bh),
            "edit": (x0 + add_w + gap, y0, x0 + add_w + gap + edit_w, y0 + bh),
        }
        specs = [("add", "+ Add app", p.on_accent, self.f_btn), ("edit", "Edit list", p.text, self.f_btn_sm)]
        buttons_right = x0 + add_w + gap + edit_w
        if drawer_w > 0 and self.hidden_apps:
            if single:
                dx0 = buttons_right + gap
                dx1 = dx0 + drawer_w
                buttons_right = dx1
            else:
                dx1 = self.view_w - px(PAD)
                dx0 = dx1 - drawer_w
            self._btn_rects["drawer"] = (dx0, y0, dx1, y0 + bh)
            specs.append(("drawer", f"Drawer ({len(self.hidden_apps)})", p.muted, self.f_btn_sm))

        self._btn_items = {}
        for name, label, colour, font in specs:
            bx0, by0, bx1, by1 = self._btn_rects[name]
            self._btn_items[name] = c.create_image(bx0, by0, anchor="nw", image=self._images[name])
            c.create_text((bx0 + bx1) // 2, (by0 + by1) // 2, text=label, fill=colour, font=font)

        if single:
            avail_s = max(px(80), self.view_w - px(PAD) - buttons_right - px(16))
            self._status_max_w = avail_s
            self.status_id = c.create_text(
                self.view_w - px(PAD), y0 + bh // 2, anchor="e",
                text="", font=self.f_status, fill=p.muted,
            )
            bar_h = y0 + bh + px(BAR_PAD)
        else:
            avail_s = max(px(80), self.view_w - 2 * px(PAD))
            self._status_max_w = avail_s
            self.status_id = c.create_text(
                x0, y0 + bh + px(8), anchor="nw", width=avail_s,
                text="", font=self.f_status, fill=p.muted,
            )
            bar_h = y0 + bh + px(8) + px(STATUS_H)
        c.configure(width=self.view_w, height=bar_h)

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
        hdr_h = self._header_height()
        bar_h = self._bar_height()
        unit_h = TILE_H if self.view == "icons" else ROW_H
        if self._fit_height:
            height = min(self._content_height(), self._max_list_height()) + hdr_h + bar_h
        elif first:
            saved_h = self.px(self._layout.get("height", 0))
            height = max(saved_h, self.px(unit_h + PAD) + hdr_h + bar_h)
            self.view_h = height
        else:
            height = self.view_h or self.root.winfo_height()
        self._set_size = (width, height)
        if first:
            sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
            height = min(height, max(self.px(320), sh - self.px(60)))
            self._set_size = (width, height)
            if not self._fit_height:
                self.view_h = height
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
        if not self.hover:
            return None
        if self.hover == ("hdr", "utilitybelt"):
            return "Open full UtilityBelt hardware monitor"
        if self.hover == ("hdr", "zoom_reset"):
            return "Reset window height to 100% tile scale"
        if self.hover == ("hdr", "telem_toggle"):
            return "Hide live system panel" if self.telemetry_enabled else "Show live system panel"
        if self.hover == ("hdr", "theme"):
            return "Switch to light theme" if self.pal.dark else "Switch to dark theme"
        if self.hover == ("hdr", "vpn"):
            tunnels = [v.name for v in self._vpn_snap.active_tunnels]
            meshes = [v.name for v in self._vpn_snap.active_meshes]
            if tunnels:
                extra = f" · {', '.join(meshes)} (mesh)" if meshes else ""
                return f"VPN ON: {', '.join(tunnels)}{extra} — click to toggle"
            if meshes:
                return f"VPN off · {', '.join(meshes)} (mesh) — click to manage"
            return "VPN controls — click to manage installed VPNs"
        if self.hover[0] == "sec" and len(self.hover) >= 2:
            g = self.hover[1]
            return f"Click to expand {g}" if g in self._collapsed_groups else f"Click to collapse {g}"
        if self.view != "icons" or len(self.hover) < 2:
            return None
        if self.hover[0] not in ("row", "stop", "menu"):
            return None
        idx = self.hover[1]
        if not 0 <= idx < len(self.apps):
            return None
        app = self.apps[idx]
        if self.hover[0] == "stop":
            mode = self._stop_mode(idx)
            if mode == "armed":
                return f"Click again to stop {app.name}"
            return f"Stop {app.name}  ·  2-click confirm"
        parts = [app.name]
        if idx < len(self.states) and self.states[idx] is True:
            parts.append("Running")
        if getattr(app, "menu", ()):
            parts.append(f"{len(app.menu)} items (▾)")
        return "  ·  ".join(parts)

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
            if self._bar_is_single_row():
                text = ((f"{keys} launch  ·  Shift+{keys} stop  ·  " if keys else "")
                        + "Ctrl+F search  ·  Right-click menu")
            else:
                text = ((f"{keys} launch  ·  Shift+{keys} stop  ·  " if keys else "")
                        + "Right-click: more")
            kind = "hint"
        self.bar.itemconfigure(self.status_id, text=self._clip(text),
                               fill=self.pal.error if kind == "error" else self.pal.muted)

    def _clip(self, text: str) -> str:
        max_w = getattr(self, "_status_max_w", max(self.px(80), self.view_w - 2 * self.px(PAD)))
        if self._bar_is_single_row():
            return self._fit(text, self.f_status, max_w)
        limit = 2 * int(max_w / max(1, self.f_status.measure("n")) * 1.15)
        return text if len(text) <= limit else text[: max(4, limit - 1)].rstrip() + "…"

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
        changed = (visible != self.unfiltered_apps) or (hidden != self.hidden_apps)
        self.all_apps = list(result.apps)
        self.unfiltered_apps = visible
        self.hidden_apps = hidden
        usage.ensure_seen(self.apps_path, [a.name for a in self.all_apps])

        if result.theme != self._file_theme:
            self._file_theme = result.theme
            self._check_theme()
        if changed or force:
            self.disarm(repaint=False)
            self._all_states = {a.name: self._all_states.get(a.name) for a in self.unfiltered_apps}
            if changed:
                self._all_states = {a.name: None for a in self.unfiltered_apps}
            self.apps = self._filter_apps()
            self.states = [self._all_states.get(a.name) for a in self.apps]
            self.cursor = None if self.cursor is None or self.cursor >= len(self.apps) else self.cursor
            self.hover = self.pressed = None
            self._draw_rows()
            if not force:
                self._draw_header()
                self._draw_bar()
                if self._fit_height:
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
        self._card_cache.clear()
        self.root.configure(bg=self.pal.window)
        self._build_images()
        self._draw_rows()
        self._draw_header()
        self._draw_bar()
        self._apply_chrome()
        self.show_hint()
        self._refresh_drawer_window()
        self._refresh_vpn_popover()

    # ------------------------------------------------------------------ live telemetry ticks
    def _telemetry_tick(self) -> None:
        try:
            if self.telemetry_enabled and self.root.state() != "iconic":
                self._refresh_telemetry()
        except Exception:
            log.exception("telemetry tick")
        if self.telemetry_enabled and not self._closed:
            self._later(TELEMETRY_EVERY_MS, self._telemetry_tick)

    def _refresh_telemetry(self) -> None:
        if self._telem_busy or self._closed or not self.telemetry_enabled or self._telem_sampler is None:
            return
        if not self.threaded:
            self._apply_telemetry(self._telem_sampler.sample())
            return
        self._telem_busy = True
        self._telem_result = None
        sampler = self._telem_sampler

        def work() -> None:
            try:
                snap = sampler.sample()
            except Exception:
                log.exception("telemetry sample")
                snap = TelemetrySnapshot()
            self._telem_result = (snap,)

        threading.Thread(target=work, name="telemetry", daemon=True).start()
        self._later(80, self._poll_telemetry)

    def _poll_telemetry(self) -> None:
        if self._telem_result is None:
            self._later(80, self._poll_telemetry)
            return
        (snap,) = self._telem_result
        self._telem_busy = False
        self._apply_telemetry(snap)

    def _apply_telemetry(self, snap: TelemetrySnapshot) -> None:
        self._telem_snap = snap
        if self._show_telemetry_strip() and hasattr(self, "_telem_y"):
            th = self.px(TELEM_SLIM_H if self._telem_compact else TELEM_FULL_H)
            self._draw_telemetry_band(self._telem_y, th)

    # ------------------------------------------------------------------ VPN discovery & popover
    def _vpn_tick(self) -> None:
        try:
            if self.root.state() != "iconic":
                self._refresh_vpn(detailed=False)
        except Exception:
            log.exception("vpn tick")
        if not self._closed:
            self._later(VPN_EVERY_MS, self._vpn_tick)

    def _refresh_vpn(self, *, detailed: bool = False) -> None:
        if self._vpn_poll_busy or self._closed:
            return
        if not self.threaded:
            self._apply_vpn(vpn.discover_vpns(detailed=detailed))
            return
        self._vpn_poll_busy = True
        self._vpn_poll_res = None

        def work() -> None:
            try:
                snap = vpn.discover_vpns(detailed=detailed)
            except Exception:
                log.exception("vpn discover")
                snap = self._vpn_snap
            self._vpn_poll_res = (snap,)

        threading.Thread(target=work, name="vpn-poll", daemon=True).start()
        self._later(80, self._poll_vpn)

    def _poll_vpn(self) -> None:
        if self._vpn_poll_res is None:
            self._later(80, self._poll_vpn)
            return
        (snap,) = self._vpn_poll_res
        self._vpn_poll_busy = False
        self._apply_vpn(snap)

    def _apply_vpn(self, snap: VpnSnapshot) -> None:
        changed = (snap.vpns != self._vpn_snap.vpns)
        self._vpn_snap = snap
        if changed:
            self._draw_header()
            self._refresh_vpn_popover()

    def open_vpn_popover(self) -> None:
        if self._vpn_win is not None and self._vpn_win.winfo_exists():
            try:
                self._vpn_win.destroy()
            except tk.TclError:
                pass
            self._vpn_win = None
            self._draw_header()
            return

        if not self._vpn_snap.vpns:
            self._vpn_snap = vpn.discover_vpns(detailed=False)

        p, px = self.pal, self.px
        win = tk.Toplevel(self.root)
        win.withdraw()
        win.title("VPN Connections")
        win.configure(bg=p.window)
        win.resizable(False, False)
        win.transient(self.root)
        self._vpn_win = win

        def on_close() -> None:
            self._vpn_win = None
            try:
                win.destroy()
            except tk.TclError:
                pass
            if not self._closed:
                self._draw_header()

        win.protocol("WM_DELETE_WINDOW", on_close)
        win.bind("<Escape>", lambda e: on_close())
        self._populate_vpn_popover(win)
        win.update_idletasks()
        w = max(px(390), win.winfo_reqwidth())
        h = win.winfo_reqheight()
        rx = self.root.winfo_rootx() + max(px(8), self.root.winfo_width() - w - px(14))
        ry = self.root.winfo_rooty() + self.px(CMD_H + 34)
        sw, sh = win.winfo_screenwidth(), win.winfo_screenheight()
        win.geometry(f"{w}x{h}+{max(0, min(rx, sw - w))}+{max(0, min(ry, sh - h - 40))}")
        win.deiconify()
        try:
            winutil.set_dark_title_bar(winutil.toplevel_hwnd(win), p.dark)
        except Exception:
            pass
        self._draw_header()
        self._refresh_vpn(detailed=True)

    def _populate_vpn_popover(self, win: tk.Toplevel) -> None:
        for child in win.winfo_children():
            child.destroy()
        p, px = self.pal, self.px
        win.configure(bg=p.window)
        win.title("VPN Connections")

        outer = tk.Frame(win, bg=p.window, padx=px(14), pady=px(12))
        outer.pack(fill="both", expand=True)

        # Header row
        hdr = tk.Frame(outer, bg=p.window)
        hdr.pack(fill="x", pady=(0, px(10)))
        tunnels_on = self._vpn_snap.active_tunnels
        sub_txt = (f"{len(tunnels_on)} internet VPN active" if tunnels_on else "No internet VPN active")
        tk.Label(hdr, text="VPN Connections", bg=p.window, fg=p.text, font=self.f_brand, anchor="w").pack(side="left")
        tk.Label(hdr, text=f"  ·  {sub_txt}", bg=p.window,
                 fg=p.cool if tunnels_on else p.muted, font=self.f_status, anchor="w").pack(side="left")

        tk.Button(
            hdr, text="↻", command=lambda: self._refresh_vpn(detailed=True),
            bg=p.secondary, fg=p.muted, activebackground=p.secondary_hover, activeforeground=p.text,
            relief="flat", bd=0, font=self.f_btn_sm, padx=px(7), pady=px(1), cursor="hand2",
            highlightthickness=1, highlightbackground=p.card_border,
        ).pack(side="right")

        if len(tunnels_on) > 1:
            tk.Button(
                hdr, text="Disconnect all", command=self._disconnect_all_vpns,
                bg=blend(p.card, p.danger, 0.18), fg=p.hot if p.dark else p.danger,
                activebackground=p.danger, activeforeground=p.on_danger,
                relief="flat", bd=0, font=self.f_stop, padx=px(8), pady=px(2), cursor="hand2",
                highlightthickness=1, highlightbackground=blend(p.card_border, p.danger, 0.55),
            ).pack(side="right", padx=(0, px(6)))

        vpns = self._vpn_snap.vpns
        if not vpns:
            empty = tk.Frame(outer, bg=p.card, padx=px(12), pady=px(12),
                             highlightthickness=1, highlightbackground=p.card_border)
            empty.pack(fill="x", pady=(0, px(6)))
            tk.Label(empty, text="No VPN clients or Windows VPNs detected.",
                     bg=p.card, fg=p.muted, font=self.f_status, anchor="w").pack(fill="x")
            tk.Button(
                empty, text="Open Windows VPN settings ↗",
                command=lambda: self._open_vpn_client(VpnEntry("win", "Windows VPN", "tunnel", False, "", "ras")),
                bg=p.secondary, fg=p.text, activebackground=p.secondary_hover, activeforeground=p.text,
                relief="flat", bd=0, font=self.f_stop, padx=px(10), pady=px(4), cursor="hand2",
                highlightthickness=1, highlightbackground=p.card_border,
            ).pack(anchor="w", pady=(px(8), 0))
        else:
            for entry in vpns:
                busy = entry.id in self._vpn_busy
                is_on = entry.connected
                is_mesh = (entry.kind == "mesh")
                border_c = (blend(p.card_border, p.warn, 0.65) if busy else
                            blend(p.card_border, p.cool, 0.60) if (is_on and not is_mesh) else
                            blend(p.card_border, p.accent, 0.45) if (is_on and is_mesh) else
                            p.card_border)
                row_f = tk.Frame(outer, bg=p.card, padx=px(11), pady=px(8),
                                 highlightthickness=1, highlightbackground=border_c)
                row_f.pack(fill="x", pady=(0, px(7)))

                dot_c = p.warn if busy else (p.cool if (is_on and not is_mesh) else (p.accent if is_on else p.subtle))
                dot_cv = tk.Canvas(row_f, width=px(10), height=px(10), bg=p.card, highlightthickness=0, bd=0)
                dot_cv.create_oval(px(1), px(1), px(9), px(9), fill=dot_c, outline="")
                dot_cv.pack(side="left", padx=(0, px(9)))

                info = tk.Frame(row_f, bg=p.card)
                info.pack(side="left", fill="x", expand=True)
                top_line = tk.Frame(info, bg=p.card)
                top_line.pack(fill="x")
                tk.Label(top_line, text=entry.name, bg=p.card, fg=p.text, font=self.f_name, anchor="w").pack(side="left")
                badge_txt = ("SWITCHING…" if busy else
                             "ON" if (is_on and not is_mesh) else
                             "MESH" if (is_on and is_mesh) else "OFF")
                badge_fg = p.warn if busy else (p.cool if (is_on and not is_mesh) else (p.accent if is_on else p.subtle))
                tk.Label(top_line, text=f"  {badge_txt}", bg=p.card, fg=badge_fg, font=self.f_telem_lbl, anchor="w").pack(side="left")
                tk.Label(info, text=entry.detail, bg=p.card, fg=p.muted, font=self.f_sub, anchor="w").pack(fill="x")

                # Right action controls
                if busy:
                    btn_txt = "Working…"
                    btn_bg, btn_fg, btn_act_bg, btn_act_fg, btn_bdr = p.secondary, p.muted, p.secondary, p.muted, p.card_border
                elif is_on:
                    btn_txt = "Turn off"
                    if is_mesh:
                        btn_bg, btn_fg = p.secondary, p.text
                        btn_act_bg, btn_act_fg = p.secondary_hover, p.text
                        btn_bdr = p.card_border
                    else:
                        btn_bg = blend(p.card, p.danger, 0.22 if p.dark else 0.10)
                        btn_fg = p.hot if p.dark else p.danger
                        btn_act_bg, btn_act_fg = p.danger, p.on_danger
                        btn_bdr = blend(p.card_border, p.danger, 0.62)
                else:
                    btn_txt = "Turn on"
                    btn_bg, btn_fg = p.accent, p.on_accent
                    btn_act_bg, btn_act_fg = p.accent_hover, p.on_accent
                    btn_bdr = p.accent

                tog = tk.Button(
                    row_f, text=btn_txt, state="disabled" if busy else "normal",
                    command=lambda e=entry, tgt=(not is_on): self._toggle_vpn_entry(e, tgt),
                    bg=btn_bg, fg=btn_fg, activebackground=btn_act_bg, activeforeground=btn_act_fg,
                    disabledforeground=p.muted, relief="flat", bd=0, font=self.f_stop,
                    padx=px(11), pady=px(4), width=8, cursor="arrow" if busy else "hand2",
                    highlightthickness=1, highlightbackground=btn_bdr,
                )
                tog.pack(side="right", padx=(px(6), 0))

                if entry.app_path:
                    tk.Button(
                        row_f, text="Open ↗",
                        command=lambda e=entry: self._open_vpn_client(e),
                        bg=p.secondary, fg=p.muted, activebackground=p.secondary_hover, activeforeground=p.text,
                        relief="flat", bd=0, font=self.f_stop, padx=px(8), pady=px(4), cursor="hand2",
                        highlightthickness=1, highlightbackground=p.card_border,
                    ).pack(side="right")

        tk.Label(
            outer,
            text="Auto-detects ProtonVPN, Tailscale, Mullvad, WARP, NordVPN & Windows VPNs",
            bg=p.window, fg=p.subtle, font=self.f_sub, anchor="w",
        ).pack(fill="x", pady=(px(3), 0))

    def _refresh_vpn_popover(self) -> None:
        if self._vpn_win is None or not self._vpn_win.winfo_exists():
            self._vpn_win = None
            return
        self._populate_vpn_popover(self._vpn_win)
        try:
            self._vpn_win.update_idletasks()
            w = max(self.px(390), self._vpn_win.winfo_reqwidth())
            h = self._vpn_win.winfo_reqheight()
            self._vpn_win.geometry(f"{w}x{h}")
        except tk.TclError:
            pass

    def _toggle_vpn_entry(self, entry: VpnEntry, target_on: bool) -> None:
        if entry.id in self._vpn_busy or self._closed:
            return
        self._vpn_busy.add(entry.id)
        verb = "Connecting" if target_on else "Disconnecting"
        self.show_status(f"{verb} {entry.name}…", "ok", 0)
        self._draw_header()
        self._refresh_vpn_popover()

        def work() -> None:
            ok, msg = vpn.toggle_vpn(entry, target_on)
            self._vpn_toggle_res.append((entry.id, ok, msg))

        if not self.threaded:
            work()
            self._poll_vpn_toggles()
            return
        threading.Thread(target=work, name=f"vpn-{entry.id}", daemon=True).start()
        self._later(120, self._poll_vpn_toggles)

    def _disconnect_all_vpns(self) -> None:
        for entry in list(self._vpn_snap.active_tunnels):
            self._toggle_vpn_entry(entry, False)

    def _poll_vpn_toggles(self) -> None:
        while self._vpn_toggle_res:
            vid, ok, msg = self._vpn_toggle_res.pop(0)
            self._vpn_busy.discard(vid)
            self.show_status(msg, "ok" if ok else "error")
            self._draw_header()
            self._refresh_vpn_popover()
            self._refresh_vpn(detailed=True)
            self._later(1800, lambda: self._refresh_vpn(detailed=False))
        if self._vpn_busy and not self._closed:
            self._later(120, self._poll_vpn_toggles)

    def _open_vpn_client(self, entry: VpnEntry) -> None:
        ok, msg = vpn.open_vpn_app(entry)
        self.show_status(msg, "ok" if ok else "error")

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
        prev_running_n = self._running_count()
        full_states = procs.running_states(self.unfiltered_apps, found, ignore_pid=os.getpid())
        new_map = {a.name: st for a, st in zip(self.unfiltered_apps, full_states)}
        map_changed = new_map != self._all_states
        self._all_states = new_map
        if self.active_filter == "running" and map_changed:
            self._sync_filtered(redraw=True)
            return
        states = [self._all_states.get(a.name) for a in self.apps]
        if states != self.states or map_changed:
            self.states = states
            self._apply_states()
            if self._running_count() != prev_running_n:
                self._draw_header()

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
            tk.Label(row_f, text=h_app.name, bg=p.card, fg=p.text, font=self.f_tile_lg, anchor="w").pack(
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
        menu.add_command(label=f"{card_mark}Compact list", command=lambda: self.set_view("cards"))
        menu.add_separator()
        tel_mark = "✓  " if self.telemetry_enabled else "     "
        menu.add_command(label=f"{tel_mark}System telemetry strip", command=self.toggle_telemetry)
        menu.add_command(label="Switch to light theme" if self.pal.dark else "Switch to dark theme",
                         command=self.toggle_theme)
        if self.view == "icons" and self.tile_scale < 0.99:
            menu.add_command(label="Reset tile scale to 100%", command=self.reset_zoom)
        if self._collapsed_groups:
            menu.add_command(label="Expand all categories", command=self._expand_all_groups)
        menu.add_separator()
        if self.view == "icons":
            for label, cols in (("5 columns", 5), ("6 columns", 6), ("8 columns", 8), ("10 columns", 10), ("12 columns", 12)):
                menu.add_command(label=label, command=lambda c=cols: self.set_columns(c))
        else:
            for label, cols in (("One column", 1), ("Two columns", 2), ("Three columns", 3),
                                ("One row (horizontal)", 0)):
                menu.add_command(label=label, command=lambda c=cols: self.set_columns(c))
        menu.add_separator()
        menu.add_command(label="Resize any edge: width reflows, height auto-scales tiles", state="disabled")
        return menu

    def _expand_all_groups(self) -> None:
        self._collapsed_groups.clear()
        self._draw_rows()
        self._draw_header()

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
        menu.add_command(label="VPN connections…", command=self.open_vpn_popover)
        if self.hidden_apps:
            menu.add_command(label=f"Drawer ({len(self.hidden_apps)})…", command=self.open_drawer)
        menu.add_cascade(label="Layout & appearance", menu=self._layout_menu(menu))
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
        snapshot = list(self.unfiltered_apps or self.apps)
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
        if result.ok:
            self._all_states[app.name] = False
        try:
            index = self.apps.index(app)
        except ValueError:
            index = None
        if index is not None and result.ok and index < len(self.states):
            self.states[index] = False
        if self.active_filter == "running" and result.ok:
            self._sync_filtered(redraw=True)
        else:
            self._apply_states()
            self._draw_header()
        self.refresh_running()
        self._after_launch()

    def close(self) -> None:
        for pop_attr in ("_drawer_win", "_vpn_win"):
            pop = getattr(self, pop_attr, None)
            if pop is not None:
                try:
                    pop.destroy()
                except tk.TclError:
                    pass
                setattr(self, pop_attr, None)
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
        self.search_entry.bind("<FocusIn>", self._on_search_focus_in)
        self.search_entry.bind("<FocusOut>", self._on_search_focus_out)
        self.search_entry.bind("<Escape>", self._on_search_escape)
        self.search_entry.bind("<Return>", self._on_search_return)
        self.search_entry.bind("<KP_Enter>", self._on_search_return)
        self.search_entry.bind("<Down>", self._on_search_down)
        for canvas in (self.header, self.list, self.bar):
            canvas.bind("<Motion>", self._on_motion)
            canvas.bind("<Leave>", self._on_leave)
            canvas.bind("<ButtonPress-1>", self._on_press)
            canvas.bind("<ButtonRelease-1>", self._on_release)
            canvas.bind("<ButtonPress-3>", self._on_right_click)
        self.list.bind("<B1-Motion>", self._on_drag)
        self.list.bind("<MouseWheel>", self._on_wheel)
        r.bind("<Configure>", self._on_configure, add="+")

    def _on_search_focus_in(self, _event) -> None:
        if not self._search_has_focus:
            self._search_has_focus = True
            self._draw_header()

    def _on_search_focus_out(self, _event) -> None:
        if self._search_has_focus:
            self._search_has_focus = False
            self._draw_header()

    def _on_search_escape(self, _event):
        if self.search_query:
            self.set_search("")
        self.root.focus_set()
        return "break"

    def _on_search_return(self, _event):
        if self.apps:
            idx = self.cursor if (self.cursor is not None and self.cursor < len(self.apps)) else 0
            self.launch_index(idx)
        return "break"

    def _on_search_down(self, _event):
        self.root.focus_set()
        if self.apps:
            self._move_cursor(0)
        return "break"

    def _on_focus_in(self, event) -> None:
        if event.widget is self.root:
            self.reload()
            self.refresh_running()

    def _on_wheel(self, event) -> None:
        try:
            view = max(1, int(self.list.winfo_height()) if self.list.winfo_ismapped() else int(self.list.cget("height")))
        except (tk.TclError, ValueError):
            view = self._visible_list_height()
        if self._content_height() > view:
            self.list.yview_scroll(-1 if event.delta > 0 else 1, "units")
            self._draw_scrollbar()

    def _on_drag(self, event) -> None:
        if self._scroll_drag is None:
            return
        start_y, start_top = self._scroll_drag
        total = self._content_height()
        try:
            view = max(1, int(self.list.winfo_height()) if self.list.winfo_ismapped() else int(self.list.cget("height")))
        except (tk.TclError, ValueError):
            view = self._visible_list_height()
        if total <= view:
            return
        dy = event.y - start_y
        track_h = max(1, view - self.px(8))
        new_top = start_top + dy / track_h
        max_top = max(0.0, 1.0 - view / total)
        self.list.yview_moveto(max(0.0, min(max_top, new_top)))
        self._draw_scrollbar()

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
        sym = event.keysym
        # Ctrl+F focuses live search
        if (event.state & 0x4) and not (event.state & 0x20000) and sym.lower() == "f":
            self._focus_search()
            return
        if event.state & 0x4 or event.state & 0x20000:
            return
        # When typing directly inside the search Entry, let Tk handle normal text input
        if getattr(event, "widget", None) is self.search_entry:
            return
        code = getattr(event, "keycode", 0)
        if event.state & 0x1 and 49 <= code <= 57 and not (event.char or "").isdigit():
            self.stop_clicked(code - 49, via_key=True)
            return
        if sym == "slash" or event.char == "/":
            self._focus_search()
            return
        if sym == "Escape":
            if self.search_query or self.active_filter != "all":
                self.reset_filters()
            else:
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
                    if r.w > 0 and (r.y < cur.y if sym == "Up" else r.y > cur.y)
                ]
                if candidates:
                    target_y = (max(self.rows[idx].y for idx in candidates) if sym == "Up"
                                else min(self.rows[idx].y for idx in candidates))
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
        total, view = self._content_height(), self._visible_list_height()
        if total <= view or index >= len(self.rows) or self.rows[index].w <= 0:
            return
        top = self.rows[index].y - self.px(PAD)
        self.list.yview_moveto(max(0.0, min(1.0, top / total)))
        self._draw_scrollbar()

    def _hit(self, event) -> Optional[tuple]:
        if event.widget is self.header:
            for key, (x0, y0, x1, y1) in self._hdr_rects.items():
                if x0 <= event.x < x1 and y0 <= event.y < y1:
                    return ("hdr", key)
            sx0, sy0, sx1, sy1 = self._search_rect
            if sx0 <= event.x < sx1 and sy0 <= event.y < sy1:
                return ("search",)
            return None
        if event.widget is self.bar:
            for name, (x0, y0, x1, y1) in self._btn_rects.items():
                if x0 <= event.x < x1 and y0 <= event.y < y1:
                    return (name,)
            return None
        x, y = event.x, self.list.canvasy(event.y)
        if self._scroll_thumb_rect:
            bx0, by0, bx1, by1 = self._scroll_thumb_rect
            if bx0 <= x < bx1 and by0 <= y < by1:
                return ("sbar",)
        if self._reset_rect:
            rx0, ry0, rx1, ry1 = self._reset_rect
            if rx0 <= x < rx1 and ry0 <= y < ry1:
                return ("reset",)
        for gname, (sx0, sy0, sx1, sy1) in self._section_rects:
            if sx0 <= x < sx1 and sy0 <= y < sy1:
                return ("sec", gname)
        for index, row in enumerate(self.rows):
            if row.w > 0 and row.x <= x < row.x + row.w and row.y <= y < row.y + row.h:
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
        hdr_dirty = (old and old[0] == "hdr") or (hit and hit[0] == "hdr")
        sbar_dirty = (old == ("sbar",)) or (hit == ("sbar",))
        reset_dirty = (old == ("reset",)) or (hit == ("reset",))
        self._repaint(old, skip_hdr=True)
        self._repaint(hit, skip_hdr=True)
        if hdr_dirty:
            self._draw_header()
        if sbar_dirty:
            self._draw_scrollbar()
        if reset_dirty:
            self._draw_rows()
        self._refresh_hint_if_idle()

    def _repaint(self, target: Optional[tuple], *, skip_hdr: bool = False) -> None:
        if not target:
            return
        kind = target[0]
        if kind in ("row", "stop", "menu"):
            idx = target[1]
            self._paint_row(idx)
            self._paint_stop(idx)
            self._paint_menu_badge(idx)
        elif kind == "hdr":
            if not skip_hdr:
                self._draw_header()
        elif kind in ("search", "sec", "sbar", "reset"):
            pass
        else:
            self._paint_button(kind)

    def _on_motion(self, event) -> None:
        hit = self._hit(event)
        self._set_hover(hit)
        cursor = "xterm" if hit == ("search",) else ("hand2" if hit else "")
        event.widget.configure(cursor=cursor)

    def _on_leave(self, event) -> None:
        self._set_hover(None)
        event.widget.configure(cursor="")

    def _on_press(self, event) -> None:
        hit = self._hit(event)
        if hit == ("search",):
            self._focus_search()
            self.pressed = None
            return
        if hit == ("sbar",):
            self._scroll_drag = (event.y, self.list.yview()[0])
            self._draw_scrollbar()
            return
        if self._search_has_focus and event.widget is not self.search_entry:
            if not (hit and hit == ("hdr", "search_clear")):
                self.root.focus_set()
        self.pressed = hit
        self.cursor = None if hit and hit[0] in ("row", "menu") else self.cursor
        self._repaint(hit)

    def _on_release(self, event) -> None:
        if self._scroll_drag is not None:
            self._scroll_drag = None
            self._draw_scrollbar()
            return
        pressed, self.pressed = self.pressed, None
        self._repaint(pressed)
        hit = self._hit(event)
        if not pressed or hit != pressed:
            return
        kind = pressed[0]
        if kind == "row":
            self.launch_index(pressed[1])
        elif kind == "stop":
            self.stop_clicked(pressed[1])
        elif kind == "menu":
            idx = pressed[1]
            rx = getattr(event, "x_root", self.root.winfo_rootx() + self.rows[idx].x + self.px(5))
            ry = getattr(event, "y_root", self.root.winfo_rooty() + self.rows[idx].y + self.px(5) + self._menu_dims[2])
            self._open_sub_menu(idx, rx, ry)
        elif kind == "sec":
            self.toggle_group_collapsed(pressed[1])
        elif kind == "reset":
            self.reset_filters()
        elif kind == "hdr":
            hk = pressed[1]
            if hk == "view_icons":
                self.set_view("icons")
            elif hk == "view_cards":
                self.set_view("cards")
            elif hk == "theme":
                self.toggle_theme()
            elif hk == "telem_toggle":
                self.toggle_telemetry()
            elif hk == "vpn":
                self.open_vpn_popover()
            elif hk == "utilitybelt":
                self.launch_utilitybelt()
            elif hk == "zoom_reset":
                self.reset_zoom()
            elif hk == "search_clear":
                self.set_search("")
                self._focus_search()
            elif hk.startswith("flt:"):
                self.set_filter(hk[4:])
        elif kind == "add":
            self.add_app()
        elif kind == "edit":
            self.edit_list()
        elif kind == "drawer":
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
                f"theme={self.pal.name} scale={self.s:.2f} tile_scale={self.tile_scale:.2f} "
                f"cols={self.cols} telem={self._telem_snap.source or 'off'} "
                f"running={running} callback_errors={self.callback_errors} note={self.file_message[0]!r}")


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

"""Icon-grid view, squircle tiles, zero-layout-shift Stop overlay, sub-menus, groups, Drawer, and usage."""
import datetime as dt
import json
import tkinter as tk
import unittest
from types import SimpleNamespace

import support
from applauncher import config, stop, ui, usage
from applauncher.procs import Proc
from test_ui import Recorder, entry


class IconGridUiTests(support.TmpDirTestCase):
    def setUp(self):
        super().setUp()
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"no display: {exc}")
        self.root.withdraw()
        self.addCleanup(self.destroy_root)
        self.launched = Recorder()
        self.edited = []
        self.running = []
        self.stops = []

    def destroy_root(self):
        try:
            if getattr(self, "app", None):
                self.app.close()
            self.root.destroy()
        except tk.TclError:
            pass

    def fake_stop(self, app, apps):
        self.stops.append(app.name)
        self.running = [p for p in self.running if f"mark-{app.name}" not in p.cmdline]
        return stop.StopResult(True, f"Stopped {app.name}")

    def make(self, path, **kw):
        opts = dict(
            scan=lambda: list(self.running),
            launch_fn=self.launched,
            edit_fn=self.edited.append,
            stop_fn=self.fake_stop,
            dark=True,
            threaded=False,
            timers=False,
            ico_path=support.ROOT / "launcher.ico",
        )
        opts.update(kw)
        self.app = ui.LauncherApp(self.root, path, **opts)
        return self.app

    def click(self, widget, x, y):
        ev = SimpleNamespace(widget=widget, x=x, y=y, delta=0)
        self.app._on_press(ev)
        self.app._on_release(ev)

    def hover_at(self, widget, x, y):
        ev = SimpleNamespace(widget=widget, x=x, y=y, delta=0)
        self.app._on_motion(ev)

    def status(self):
        return self.app.bar.itemcget(self.app.status_id, "text")

    def test_default_view_is_icon_grid_flowing_into_columns(self):
        path = self.write_json("apps.json", {"apps": [entry(f"Tool {i}", icon="glyph:radar") for i in range(1, 8)]})
        app = self.make(path)
        self.assertEqual(app.view, "icons")
        self.assertGreaterEqual(app.cols, 4)
        self.assertEqual(len(app.rows), 7)
        # First row tiles share the same y coordinate and step rightwards
        self.assertEqual(app.rows[0].y, app.rows[1].y)
        self.assertLess(app.rows[0].x, app.rows[1].x)
        # Second row sits below the first row
        self.assertGreater(app.rows[app.cols].y, app.rows[0].y)

    def test_short_name_is_shown_under_tile_and_full_name_shows_on_hover(self):
        full_title = "Spreadsheet Suite 2003 Special Edition Extended Title"
        path = self.write_json("apps.json", {"apps": [
            entry(full_title, short_name="Sheets", icon="glyph:spreadsheet"),
        ]})
        app = self.make(path)
        shown = app.list.itemcget(app.rows[0].label_id, "text")
        self.assertEqual(shown, "Sheets")
        r = app.rows[0]
        self.hover_at(app.list, r.sx + 20, r.sy + 20)
        self.assertIn(full_title, self.status())

    def test_zero_layout_shift_across_running_hover_armed_and_stop(self):
        path = self.write_json("apps.json", {"apps": [
            entry("Alpha", icon="glyph:tank"),
            entry("Beta", icon="glyph:cloud"),
            entry("Gamma", icon="glyph:mic"),
        ]})
        app = self.make(path)

        def snapshot_geometry():
            return [
                (
                    r.x, r.y, r.w, r.h, r.sx, r.sy,
                    tuple(app.list.coords(r.bg)),
                    tuple(app.list.coords(r.label_id)),
                    app._content_height(),
                )
                for r in app.rows
            ]

        baseline = snapshot_geometry()
        # Running dot appears on Beta
        self.running = [Proc(201, "x.exe", "x.exe", "x.exe mark-Beta")]
        app.refresh_running()
        self.assertEqual(app.list.itemcget(app.rows[1].dot, "state"), "normal")
        self.assertEqual(app.list.itemcget(app.rows[1].stop_img, "state"), "hidden", "quiet until hovered")
        self.assertEqual(snapshot_geometry(), baseline, "zero shift when running dot lights up")

        # Hover reveals Stop pill inside squircle bounds
        r1 = app.rows[1]
        self.hover_at(app.list, r1.sx + 20, r1.sy + 20)
        self.assertEqual(app.list.itemcget(r1.stop_img, "state"), "normal")
        self.assertEqual(app.list.itemcget(r1.stop_txt, "text"), "Stop")
        self.assertEqual(snapshot_geometry(), baseline, "zero shift on hover Stop reveal")

        # Click 1 on Stop arms to red Confirm without moving any tile or label
        sx0, sy0, sx1, sy1 = app._stop_box(1)
        self.click(app.list, (sx0 + sx1) // 2, (sy0 + sy1) // 2)
        self.assertEqual(app.armed, 1)
        self.assertEqual(app.list.itemcget(r1.stop_txt, "text"), "Confirm")
        self.assertEqual(snapshot_geometry(), baseline, "zero shift when Stop arms to Confirm")

        # Click 2 stops Beta and returns cleanly to baseline
        ax0, ay0, ax1, ay1 = app._stop_box(1)
        self.click(app.list, (ax0 + ax1) // 2, (ay0 + ay1) // 2)
        self.assertEqual(self.stops, ["Beta"])
        self.assertIs(app.states[1], False)
        self.assertEqual(snapshot_geometry(), baseline, "zero shift after stopping")

    def test_group_headers_partition_tiles_in_stable_order(self):
        path = self.write_json("apps.json", {"apps": [
            entry("Tank Sim", group="Games & AI", icon="glyph:tank"),
            entry("Hub", group="Dashboards", icon="glyph:home"),
            entry("Arena", group="Games & AI", icon="glyph:swords"),
        ]})
        app = self.make(path)
        self.assertEqual([a.name for a in app.apps], ["Tank Sim", "Arena", "Hub"])
        canvas_texts = [app.list.itemcget(i, "text") for i in app.list.find_all() if app.list.type(i) == "text"]
        self.assertIn("GAMES & AI", canvas_texts)
        self.assertIn("DASHBOARDS", canvas_texts)
        self.assertEqual(app.rows[0].y, app.rows[1].y)
        self.assertGreater(app.rows[2].y, app.rows[0].y + app.px(ui.TILE_H))

    def test_submenu_badge_and_launching_submenu_item(self):
        launched_cmds = []

        def record_app(a):
            launched_cmds.append((a.name, a.command, a.args, a.working_dir))

        path = self.write_json("apps.json", {"apps": [{
            "name": "Doc Reader",
            "command": r"C:\Windows\System32\notepad.exe",
            "working_dir": r"C:\Windows",
            "icon": "glyph:doc",
            "menu": [
                {"name": "Live View", "command": r"C:\Windows\System32\notepad.exe", "args": ["--viewer"]},
                {"name": "CSV Table", "command": r"C:\Windows\System32\notepad.exe", "args": ["--tab", "csv"]},
            ],
        }]})
        app = self.make(path, launch_fn=record_app)
        self.assertTrue(app.rows[0].has_menu)
        mx0, my0, mx1, my1 = app._menu_box(0)
        hit = app._hit(SimpleNamespace(widget=app.list, x=(mx0 + mx1) // 2, y=(my0 + my1) // 2))
        self.assertEqual(hit, ("menu", 0))

        app.launch_menu_item(0, app.apps[0].menu[1])
        self.assertEqual(launched_cmds, [
            ("CSV Table", r"C:\Windows\System32\notepad.exe", ("--tab", "csv"), r"C:\Windows"),
        ])

    def test_hidden_drawer_button_move_and_restore(self):
        path = self.write_json("apps.json", {"apps": [
            entry("Main App", icon="glyph:rocket"),
            entry("Dusty App", hidden=True, icon="glyph:doc"),
        ]})
        app = self.make(path)
        self.assertEqual([a.name for a in app.apps], ["Main App"])
        self.assertEqual([a.name for a in app.hidden_apps], ["Dusty App"])
        self.assertIn("drawer", app._btn_rects)

        # Move Main App to Drawer
        self.assertTrue(app.move_to_drawer(0))
        self.assertEqual(app.apps, [])
        self.assertEqual(len(app.hidden_apps), 2)

        # Open Drawer popover and restore Dusty App
        app.open_drawer()
        self.assertIsNotNone(app._drawer_win)
        self.assertTrue(app.restore_from_drawer("Dusty App"))
        self.assertEqual([a.name for a in app.apps], ["Dusty App"])
        self.assertEqual([a.name for a in app.hidden_apps], ["Main App"])

        # Restore remaining app -> Drawer button disappears
        self.assertTrue(app.restore_from_drawer("Main App"))
        self.assertEqual(len(app.hidden_apps), 0)
        self.assertNotIn("drawer", app._btn_rects)

    def test_layout_view_toggle_persists_between_icons_and_cards(self):
        path = self.write_json("apps.json", {"apps": [entry("Alpha"), entry("Beta")]})
        app = self.make(path)
        self.assertEqual(app.view, "icons")
        app.set_view("cards")
        self.assertEqual(app.view, "cards")
        saved = config.load_apps(path)
        self.assertEqual(saved.layout.get("view"), "cards")
        app.set_view("icons")
        self.assertEqual(app.view, "icons")
        self.assertEqual(config.load_apps(path).layout.get("view"), "icons")

    def test_usage_tracking_records_first_seen_and_opens_explicitly(self):
        path = self.write_json("apps.json", {"apps": [entry("Alpha")]})
        # By default .tmp is skipped
        self.assertFalse(usage.record_open(path, "Alpha"))
        self.assertFalse(usage.usage_path_for(path).exists())

        # With allow_temp=True, atomic tracking works cleanly
        t0 = dt.datetime(2026, 11, 1, 12, 0, tzinfo=dt.timezone.utc)
        t1 = dt.datetime(2026, 11, 28, 9, 30, tzinfo=dt.timezone.utc)
        self.assertTrue(usage.ensure_seen(path, ["Alpha", "Beta"], now=t0, allow_temp=True))
        data = usage.load_usage(path)
        self.assertEqual(data["Alpha"]["opens"], 0)
        self.assertIsNone(data["Alpha"]["last_opened"])

        self.assertTrue(usage.record_open(path, "Alpha", now=t1, allow_temp=True))
        data = usage.load_usage(path)
        self.assertEqual(data["Alpha"]["opens"], 1)
        self.assertEqual(data["Alpha"]["first_seen"], t0.isoformat(timespec="seconds"))
        self.assertEqual(data["Alpha"]["last_opened"], t1.isoformat(timespec="seconds"))


if __name__ == "__main__":
    unittest.main()

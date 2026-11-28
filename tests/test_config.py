"""Loading and validating apps.json."""
import datetime as dt
import json
import unittest
from pathlib import Path

import support  # noqa: F401  (sets up sys.path and temp dirs)
from applauncher import config, usage
from applauncher.config import App, MenuItem


class LoadValidTests(support.TmpDirTestCase):
    def test_full_entry(self):
        path = self.write_json("apps.json", {"apps": [{
            "name": "Thing", "command": "C:\\x\\thing.exe", "args": ["-a", "b c"],
            "working_dir": "C:\\x", "icon": "C:\\x\\thing.ico,2", "needs_console": True,
            "window": "Minimized", "launch_all": False, "match": ["one", " two "], "_note": "hi",
        }]})
        result = config.load_apps(path)
        self.assertTrue(result.ok)
        self.assertEqual(result.errors, [])
        self.assertEqual(result.warnings, [])
        self.assertEqual(result.apps, [App(
            name="Thing", command="C:\\x\\thing.exe", args=("-a", "b c"), working_dir="C:\\x",
            icon="C:\\x\\thing.ico,2", needs_console=True, window="minimized", launch_all=False,
            match=("one", "two"), note="hi")])

    def test_defaults(self):
        path = self.write_json("apps.json", {"apps": [{"name": "A", "command": "a.exe"}]})
        (app,) = config.load_apps(path).apps
        self.assertEqual(app.args, ())
        self.assertEqual(app.working_dir, "")
        self.assertEqual(app.icon, "")
        self.assertFalse(app.needs_console)
        self.assertEqual(app.window, "normal")
        self.assertTrue(app.launch_all)
        self.assertEqual(app.match, ())

    def test_args_may_be_one_string_and_cwd_is_an_alias(self):
        path = self.write_json("apps.json", {"apps": [
            {"name": "A", "command": "a.exe", "args": "/c \"x y\"", "cwd": "C:\\w"}]})
        (app,) = config.load_apps(path).apps
        self.assertEqual(app.args, '/c "x y"')
        self.assertEqual(app.working_dir, "C:\\w")

    def test_help_and_underscore_keys_are_comments(self):
        path = self.write_json("apps.json", {"_help": {"x": 1}, "_other": [1, 2], "apps": [
            {"name": "A", "command": "a.exe", "_note": "n", "_anything": 3}]})
        result = config.load_apps(path)
        self.assertTrue(result.ok)
        self.assertEqual(result.warnings, [])
        self.assertEqual(len(result.apps), 1)

    def test_plain_top_level_list_is_accepted(self):
        path = self.write_json("apps.json", [{"name": "A", "command": "a.exe"}])
        self.assertEqual([a.name for a in config.load_apps(path).apps], ["A"])

    def test_empty_list_is_fine(self):
        result = config.load_apps(self.write_json("apps.json", {"apps": []}))
        self.assertTrue(result.ok)
        self.assertEqual(result.apps, [])

    def test_utf8_bom_from_notepad_is_tolerated(self):
        path = self.tmp / "apps.json"
        path.write_bytes(b"\xef\xbb\xbf" + json.dumps({"apps": [{"name": "A", "command": "a.exe"}]}).encode())
        self.assertEqual(len(config.load_apps(path).apps), 1)


class BrokenFileTests(support.TmpDirTestCase):
    def test_broken_json_reports_line_and_column_and_is_not_ok(self):
        path = self.write_text("apps.json", '{\n  "apps": [\n    {"name": "A", "command": "a.exe"},\n  ]\n}\n')
        result = config.load_apps(path)
        self.assertFalse(result.ok)
        self.assertEqual(result.apps, [])
        self.assertIn("not valid JSON", result.message)
        self.assertRegex(result.message, r"line 3, column \d+")

    def test_garbage(self):
        result = config.load_apps(self.write_text("apps.json", "this is not json"))
        self.assertFalse(result.ok)
        self.assertTrue(result.errors)

    def test_empty_file(self):
        result = config.load_apps(self.write_text("apps.json", ""))
        self.assertFalse(result.ok)

    def test_missing_file(self):
        result = config.load_apps(self.tmp / "nope.json")
        self.assertFalse(result.ok)
        self.assertIn("not found", result.message)

    def test_wrong_shapes(self):
        for data, needle in (({"apps": "x"}, "must be a list"), ({"nothing": []}, 'no "apps" list'),
                             ("just text", "must be an object"), (42, "must be an object")):
            with self.subTest(data=data):
                result = config.load_apps(self.write_json("apps.json", data))
                self.assertFalse(result.ok)
                self.assertIn(needle, result.message)

    def test_non_utf8_bytes(self):
        path = self.tmp / "apps.json"
        path.write_bytes(b'{"apps": [{"name": "\xff\xfe", "command": "a"}]}')
        result = config.load_apps(path)
        self.assertFalse(result.ok)
        self.assertIn("Could not read", result.message)


class BadEntryTests(support.TmpDirTestCase):
    def test_bad_entries_are_skipped_and_named_but_good_ones_load(self):
        path = self.write_json("apps.json", {"apps": [
            {"name": "Good", "command": "good.exe"},
            {"command": "no-name.exe"},
            {"name": "NoCommand"},
            {"name": "BadArgs", "command": "x.exe", "args": [1, 2]},
            {"name": "BadBool", "command": "x.exe", "needs_console": "yes"},
            {"name": "BadWindow", "command": "x.exe", "window": "fullscreen"},
            {"name": "BadMatch", "command": "x.exe", "match": 5},
            "not an object",
            {"name": "Good2", "command": "good2.exe"},
        ]})
        result = config.load_apps(path)
        self.assertTrue(result.ok)
        self.assertEqual([a.name for a in result.apps], ["Good", "Good2"])
        self.assertEqual(len(result.errors), 7)
        joined = "\n".join(result.errors)
        for needle in ("entry 2", "'name' is required", "NoCommand", "BadArgs", "BadBool", "BadWindow",
                       "BadMatch", "entry 8"):
            self.assertIn(needle, joined)
        self.assertIn("(+6 more)", result.message)

    def test_unknown_key_is_a_warning_not_an_error(self):
        path = self.write_json("apps.json", {"apps": [{"name": "A", "command": "a.exe", "needsconsole": True}]})
        result = config.load_apps(path)
        self.assertEqual(len(result.apps), 1)
        self.assertEqual(result.errors, [])
        self.assertIn("needsconsole", result.warnings[0])

    def test_blank_name_or_command_counts_as_missing(self):
        path = self.write_json("apps.json", {"apps": [{"name": "  ", "command": "a.exe"},
                                                       {"name": "A", "command": ""}]})
        result = config.load_apps(path)
        self.assertEqual(result.apps, [])
        self.assertEqual(len(result.errors), 2)


class SkeletonTests(support.TmpDirTestCase):
    def test_ensure_file_creates_a_loadable_starter_and_never_overwrites(self):
        path = self.tmp / "apps.json"
        self.assertTrue(config.ensure_file(path))
        result = config.load_apps(path)
        self.assertTrue(result.ok)
        self.assertEqual(result.errors, [])
        self.assertEqual(len(result.apps), 1)
        self.assertIn("_help", json.loads(path.read_text(encoding="utf-8")))
        path.write_text('{"apps": []}', encoding="utf-8")
        self.assertFalse(config.ensure_file(path))
        self.assertEqual(path.read_text(encoding="utf-8"), '{"apps": []}')


class ShippedFileTests(unittest.TestCase):
    """apps.example.json: the starter copied to apps.json on first start (apps.json itself is not in git)."""

    @classmethod
    def setUpClass(cls):
        cls.path = support.EXAMPLE_APPS
        cls.raw = json.loads(cls.path.read_text(encoding="utf-8"))
        cls.result = config.load_apps(cls.path)

    def test_loads_cleanly(self):
        self.assertTrue(self.result.ok)
        self.assertEqual(self.result.errors, [])
        self.assertEqual(self.result.warnings, [])

    def test_help_comes_first_and_documents_every_field(self):
        self.assertEqual(next(iter(self.raw)), "_help")
        for field in ("name", "short_name", "group", "hidden", "menu", "command", "args", "working_dir",
                      "icon", "needs_console"):
            self.assertIn(field, self.raw["_help"])

    def test_sample_apps_loads_cleanly(self):
        result = config.load_apps(support.SAMPLE_APPS)
        self.assertTrue(result.ok)
        self.assertEqual(result.errors, [])
        self.assertEqual(result.warnings, [])

    def test_at_most_nine_apps_have_number_keys_but_list_is_short(self):
        self.assertLessEqual(len(self.result.apps), 9)


class IconGridFieldsTests(support.TmpDirTestCase):
    def test_short_name_group_hidden_and_display_name(self):
        path = self.write_json("apps.json", {"apps": [
            {"name": "Very Long App Name", "short_name": "Short", "group": "Tools", "hidden": True,
             "command": "a.exe"},
            {"name": "Plain", "command": "b.exe"},
        ]})
        result = config.load_apps(path)
        self.assertTrue(result.ok)
        self.assertEqual(result.warnings, [])
        a, b = result.apps
        self.assertEqual(a.short_name, "Short")
        self.assertEqual(a.display_name, "Short")
        self.assertEqual(a.group, "Tools")
        self.assertTrue(a.hidden)
        self.assertEqual(b.display_name, "Plain")
        self.assertEqual(b.group, "")
        self.assertFalse(b.hidden)

    def test_menu_items_and_to_app(self):
        path = self.write_json("apps.json", {"apps": [{
            "name": "Suite",
            "command": "C:\\Tools\\suite.exe",
            "working_dir": "C:\\Tools",
            "menu": [
                {"name": "Sub A", "command": "sub_a.exe", "args": ["--fast"], "options": "--quiet",
                 "needs_console": True, "window": "Minimized", "_note": "first"},
                {"name": "Sub B", "command": "sub_b.exe", "cwd": "C:\\Other", "args": "/c foo"},
            ],
        }]})
        result = config.load_apps(path)
        self.assertTrue(result.ok)
        self.assertEqual(result.warnings, [])
        (app,) = result.apps
        self.assertEqual(len(app.menu), 2)
        m0, m1 = app.menu
        self.assertIsInstance(m0, MenuItem)
        self.assertEqual(m0.note, "first")
        sub0 = m0.to_app(app)
        self.assertEqual(sub0.working_dir, "C:\\Tools")
        self.assertEqual(sub0.args, ("--fast",))
        self.assertEqual(sub0.options, "--quiet")
        self.assertTrue(sub0.needs_console)
        self.assertEqual(sub0.window, "minimized")
        sub1 = m1.to_app(app)
        self.assertEqual(sub1.working_dir, "C:\\Other")
        self.assertEqual(sub1.args, "/c foo")
        self.assertEqual(m0.to_app().working_dir, "")

    def test_menu_validation_errors_and_warnings(self):
        path = self.write_json("apps.json", {"apps": [
            {"name": "BadMenuType", "command": "a.exe", "menu": "nope"},
            {"name": "BadMenuItemType", "command": "a.exe", "menu": ["not-a-dict"]},
            {"name": "BadMenuItemField", "command": "a.exe", "menu": [{"name": "Sub"}]},
            {"name": "BadMenuWindow", "command": "a.exe", "menu": [
                {"name": "Sub", "command": "b.exe", "window": "huge"}]},
            {"name": "WarnMenuKey", "command": "a.exe", "menu": [
                {"name": "Sub", "command": "b.exe", "bogus": 1}]},
        ]})
        result = config.load_apps(path)
        self.assertTrue(result.ok)
        self.assertEqual([a.name for a in result.apps], ["WarnMenuKey"])
        self.assertEqual(len(result.errors), 4)
        self.assertEqual(len(result.warnings), 1)
        self.assertIn("bogus", result.warnings[0])

    def test_layout_view(self):
        for raw_view, expected in (("icons", "icons"), ("CARDS", "cards")):
            path = self.write_json("apps.json", {"layout": {"width": 700, "height": 500, "view": raw_view},
                                                 "apps": []})
            result = config.load_apps(path)
            self.assertEqual(result.warnings, [])
            self.assertEqual(result.layout, {"width": 700, "height": 500, "view": expected})

        bad = self.write_json("apps.json", {"layout": {"width": 700, "view": "grid"}, "apps": []})
        res = config.load_apps(bad)
        self.assertEqual(res.layout, {"width": 700})
        self.assertEqual(len(res.warnings), 1)
        self.assertIn("layout.view", res.warnings[0])

    def test_set_hidden(self):
        path = self.write_json("apps.json", {"apps": [{"name": "Alpha", "command": "a.exe"}]})
        config.set_hidden(path, "Alpha", True, index=0)
        self.assertTrue(config.load_apps(path).apps[0].hidden)
        config.set_hidden(path, "Alpha", False)
        raw = json.loads(path.read_text(encoding="utf-8"))
        self.assertNotIn("hidden", raw["apps"][0])
        self.assertFalse(config.load_apps(path).apps[0].hidden)


class UsageTests(support.TmpDirTestCase):
    def test_usage_path_and_temp_detection(self):
        apps_file = self.tmp / "apps.json"
        self.assertEqual(usage.usage_path_for(apps_file), self.tmp / "usage.json")
        self.assertEqual(usage.usage_path_for(self.tmp / "usage.json"), self.tmp / "usage.json")
        self.assertTrue(usage.is_temp_path(apps_file))
        self.assertFalse(usage.is_temp_path(Path("C:/ExampleWorkspace/apps.json")))

    def test_load_missing_or_invalid_returns_empty(self):
        apps_file = self.tmp / "apps.json"
        self.assertEqual(usage.load_usage(apps_file), {})
        (self.tmp / "usage.json").write_text("{not json", encoding="utf-8")
        self.assertEqual(usage.load_usage(apps_file), {})

    def test_skips_temp_by_default_and_writes_when_allow_temp(self):
        apps_file = self.tmp / "apps.json"
        t0 = dt.datetime(2026, 11, 28, 9, 0, 0, tzinfo=dt.timezone.utc)
        t1 = dt.datetime(2026, 11, 28, 9, 5, 0, tzinfo=dt.timezone.utc)

        self.assertFalse(usage.ensure_seen(apps_file, ["Alpha"], now=t0))
        self.assertFalse(usage.record_open(apps_file, "Alpha", now=t0))
        self.assertFalse((self.tmp / "usage.json").exists())

        self.assertTrue(usage.ensure_seen(apps_file, ["Alpha", "Beta"], now=t0, allow_temp=True))
        self.assertFalse(usage.ensure_seen(apps_file, ["Alpha", "Beta"], now=t1, allow_temp=True))
        data = usage.load_usage(apps_file)
        self.assertEqual(data["Alpha"], {"first_seen": "2026-11-28T09:00:00+00:00", "last_opened": None, "opens": 0})
        self.assertEqual(data["Beta"], {"first_seen": "2026-11-28T09:00:00+00:00", "last_opened": None, "opens": 0})

        self.assertTrue(usage.record_open(apps_file, "Alpha", now=t1, allow_temp=True))
        self.assertTrue(usage.record_open(apps_file, "Gamma", now=t1, allow_temp=True))
        data = usage.load_usage(apps_file)
        self.assertEqual(data["Alpha"], {
            "first_seen": "2026-11-28T09:00:00+00:00",
            "last_opened": "2026-11-28T09:05:00+00:00",
            "opens": 1,
        })
        self.assertEqual(data["Gamma"], {
            "first_seen": "2026-11-28T09:05:00+00:00",
            "last_opened": "2026-11-28T09:05:00+00:00",
            "opens": 1,
        })


if __name__ == "__main__":
    unittest.main()

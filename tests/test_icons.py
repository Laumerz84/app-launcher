"""Unit tests for procedural SDF vector icons and .ico generation."""
import string
import struct
import time
import unittest

import support
from applauncher import gfx, icons


class GlyphSpecAndMotifTests(unittest.TestCase):
    def test_aliases_map_to_valid_motifs(self):
        for alias, target in icons.ALIASES.items():
            self.assertIn(target, icons.MOTIFS, alias)

    def test_parse_glyph_spec(self):
        for motif in icons.MOTIFS:
            self.assertEqual(icons.parse_glyph_spec(f"glyph:{motif}"), motif)
            self.assertEqual(icons.parse_glyph_spec(f"  GLYPH: {motif.upper()}  "), motif)
        for alias, target in icons.ALIASES.items():
            self.assertEqual(icons.parse_glyph_spec(f"glyph:{alias}"), target)
        self.assertEqual(icons.parse_glyph_spec("glyph:unknown_icon_name"), "monogram")
        self.assertIsNone(icons.parse_glyph_spec("C:/tools/app.exe"))
        self.assertIsNone(icons.parse_glyph_spec(""))

    def test_auto_motif_covers_all_categories(self):
        cases = [
            ("Tank Duel", "", (), "tank"),
            ("Arena Fight", "", (), "swords"),
            ("Radar Scanner", "", (), "radar"),
            ("Budget Spreadsheet", "sheet.csv", (), "spreadsheet"),
            ("PowerShell Console", "pwsh.exe", (), "terminal"),
            ("Cloud Server Monitor", "", (), "cloud"),
            ("Voice Tuner", "", (), "mic"),
            ("Audio Synth Jam", "", (), "waveform"),
            ("Screen Capture Cam", "", (), "camera"),
            ("Orbit Simulator", "rocket.exe", (), "orbit"),
            ("Home Hub", "", (), "home"),
            ("Gene Lab", "evolve.py", (), "dna"),
            ("Document Reader", "notes.html", (), "doc"),
            ("Repo Sync", "git", ("pull",), "sync"),
            ("Ray Benchmark", "spark.py", (), "sparkles"),
            ("SQLite Database", "duckdb.exe", (), "database"),
            ("Custom Utility", "mytool.exe", (), "monogram"),
        ]
        for name, cmd, args, expected in cases:
            self.assertEqual(icons.auto_motif(name, cmd, args), expected, name)

    def test_motif_palette_structure_and_monogram_determinism(self):
        for motif in icons.MOTIFS:
            pal = icons.motif_palette(motif, "Sample App")
            self.assertEqual(len(pal), 4)
            for rgb in pal:
                self.assertEqual(len(rgb), 3)
                self.assertTrue(all(0 <= c <= 255 for c in rgb))
        self.assertEqual(icons.motif_palette("monogram", "Alpha "), icons.motif_palette("monogram", "alpha"))
        self.assertNotEqual(icons.motif_palette("monogram", "Alpha"), icons.motif_palette("monogram", "Omega"))


class SdfPrimitiveTests(unittest.TestCase):
    def test_basic_sdf_signs(self):
        self.assertLess(icons.sdf_circle(0.5, 0.5, 0.5, 0.5, 0.2), 0.0)
        self.assertGreater(icons.sdf_circle(0.9, 0.9, 0.5, 0.5, 0.2), 0.0)
        self.assertLess(icons.sdf_box(0.5, 0.5, 0.5, 0.5, 0.2, 0.1), 0.0)
        self.assertGreater(icons.sdf_box(0.9, 0.5, 0.5, 0.5, 0.2, 0.1), 0.0)
        self.assertLess(icons.sdf_round_box(0.5, 0.5, 0.5, 0.5, 0.2, 0.2, 0.05), 0.0)
        self.assertLess(icons.sdf_segment(0.5, 0.5, 0.2, 0.5, 0.8, 0.5, 0.05), 0.0)
        self.assertGreater(icons.sdf_segment(0.5, 0.8, 0.2, 0.5, 0.8, 0.5, 0.05), 0.0)
        self.assertLess(icons.sdf_ring(0.7, 0.5, 0.5, 0.5, 0.2, 0.03), 0.0)
        self.assertGreater(icons.sdf_ring(0.5, 0.5, 0.5, 0.5, 0.2, 0.03), 0.0)
        self.assertLess(icons.sdf_triangle(0.5, 0.5, 0.2, 0.8, 0.8, 0.8, 0.5, 0.2), 0.0)
        self.assertGreater(icons.sdf_triangle(0.1, 0.1, 0.2, 0.8, 0.8, 0.8, 0.5, 0.2), 0.0)
        sq = ((0.2, 0.2), (0.8, 0.2), (0.8, 0.8), (0.2, 0.8))
        self.assertLess(icons.sdf_polygon(0.5, 0.5, sq), 0.0)
        self.assertGreater(icons.sdf_polygon(0.1, 0.5, sq), 0.0)


class GlyphAndTileRenderTests(support.TmpDirTestCase):
    def test_all_motifs_render_valid_40x40_glyph_and_png_quickly(self):
        icons._GLYPH_CACHE.clear()
        for motif in icons.MOTIFS:
            t0 = time.perf_counter()
            rgba = icons.render_glyph_rgba(motif, 40, label="Sample")
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            self.assertLess(elapsed_ms, 45.0, f"{motif} cold render took {elapsed_ms:.2f} ms")
            self.assertEqual(len(rgba), 40 * 40 * 4)
            # Corner (0, 0) must be fully transparent
            self.assertEqual(rgba[3], 0, f"{motif} corner should be transparent")
            # Interior must contain opaque/visible pixels
            alphas = rgba[3::4]
            opaque_count = sum(1 for a in alphas if a > 0)
            self.assertGreater(opaque_count, 50, f"{motif} has too few visible pixels")

            png = icons.render_glyph_png(motif, 40, label="Sample")
            self.assertEqual(gfx.png_size(png), (40, 40))

    def test_monogram_all_letters_digits_and_fallback(self):
        rendered = {}
        for ch in string.ascii_uppercase + string.digits + "?":
            label = "!!!" if ch == "?" else ch
            rgba = icons.render_glyph_rgba("monogram", 40, label=label)
            self.assertEqual(len(rgba), 40 * 40 * 4)
            self.assertEqual(rgba[3], 0)
            non_zero = sum(1 for a in rgba[3::4] if a > 0)
            self.assertGreater(non_zero, 40, f"monogram {ch!r} too empty")
            rendered[ch] = rgba
        self.assertEqual(len(set(rendered.values())), len(rendered))

    def test_tile_render_has_clear_corner_and_solid_center(self):
        rgba = icons.render_tile_rgba("orbit", 48, label="Orbit")
        self.assertEqual(len(rgba), 48 * 48 * 4)
        self.assertEqual(rgba[3], 0)
        center = (24 * 48 + 24) * 4
        self.assertEqual(rgba[center + 3], 255)


class IcoWriterTests(support.TmpDirTestCase):
    def test_build_motif_ico_header_and_entries(self):
        t0 = time.perf_counter()
        data = icons.build_motif_ico("radar")
        elapsed_s = time.perf_counter() - t0
        self.assertLess(elapsed_s, 0.4, f"build_motif_ico took {elapsed_s:.3f} s")

        reserved, kind, count = struct.unpack("<HHH", data[:6])
        self.assertEqual((reserved, kind, count), (0, 1, 7))
        sizes = []
        for i in range(count):
            w, h, _, _, planes, bpp, length, offset = struct.unpack("<BBBBHHII", data[6 + 16 * i:22 + 16 * i])
            size = w or 256
            sizes.append(size)
            self.assertEqual(w, h)
            self.assertEqual(planes, 1)
            self.assertEqual(bpp, 32)
            self.assertLessEqual(offset + length, len(data))
            frame = data[offset:offset + length]
            if size >= 256:
                self.assertEqual(frame[:8], b"\x89PNG\r\n\x1a\n")
            else:
                self.assertEqual(struct.unpack("<Iii", frame[:12]), (40, size, size * 2))
        self.assertEqual(sizes, [16, 24, 32, 48, 64, 128, 256])

    def test_cli_write_icos_writes_all_motifs(self):
        out_dir = self.tmp / "icos"
        rc = icons.main(["--write-icos", str(out_dir)])
        self.assertEqual(rc, 0)
        for motif in icons.MOTIFS:
            ico_path = out_dir / f"{motif}.ico"
            self.assertTrue(ico_path.is_file(), f"missing {ico_path.name}")
            raw = ico_path.read_bytes()
            self.assertEqual(struct.unpack("<HHH", raw[:6]), (0, 1, 7))


if __name__ == "__main__":
    unittest.main()

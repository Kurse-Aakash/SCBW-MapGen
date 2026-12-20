"""Tests for the desktop front end's logic (mapgen_gui.py): folder linking, dropped paths,
settings -> generator arguments, previews and progress. No display, Tkinter or tileset
files needed."""
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import mapgen_gui as U  # noqa: E402


class Linking(unittest.TestCase):
    def test_scan_finds_files_in_subfolders_ignoring_case(self):
        with tempfile.TemporaryDirectory() as src, tempfile.TemporaryDirectory() as dest:
            deep = os.path.join(src, "StarCraft", "TileSet")
            os.makedirs(deep)
            for ext in U.EXTS:
                with open(os.path.join(deep, f"Jungle.{ext.upper()}"), "wb") as f:
                    f.write(ext.encode())
            with open(os.path.join(src, "notes.txt"), "w") as f:
                f.write("not a tileset file")
            copied, already, _ = U.scan_and_link(src, dest)
            self.assertEqual(sorted(copied), sorted(f"jungle.{e}" for e in U.EXTS))
            self.assertEqual(sorted(os.listdir(dest)), sorted(copied))
            self.assertTrue(U.tileset_state(dest)["jungle"]["complete"])
            self.assertFalse(U.tileset_state(dest)["badlands"]["complete"])
            copied, already, _ = U.scan_and_link(src, dest)         # second time: nothing new
            self.assertEqual(copied, [])
            self.assertEqual(len(already), 5)

    def test_recognises_an_install_folder(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertFalse(U.looks_like_install(d))
            os.makedirs(os.path.join(d, "Data", "data"))
            self.assertTrue(U.looks_like_install(d))


class Arguments(unittest.TestCase):
    base = dict(tileset="jungle", players=[5, 8], expansions=2, naturalWall="moat", seedMode="search",
                seedStart=3, keep=2, target=8, jobs=2, name="My {players}p map", description="Seed {seed}",
                codeInDescription=False)

    def test_search(self):
        a = U.build_args(self.base, "out", "ts")
        for want in (["--players", "5", "8"], ["--expansions", "2"], ["--natural-wall", "moat"],
                     ["--seed-start", "3"], ["--keep", "2"], ["--name", "My {players}p map"]):
            i = a.index(want[0])
            self.assertEqual(a[i:i + len(want)], want)
        self.assertIn("--no-code-in-description", a)

    def test_modes(self):
        a = U.build_args(dict(self.base, seedMode="random"), "out", "ts")
        self.assertEqual(a[a.index("--seed-start") + 1], "random")
        a = U.build_args(dict(self.base, seedMode="exact", seed="volcano"), "out", "ts")
        self.assertEqual(a[a.index("--seed") + 1], "volcano")
        a = U.build_args(dict(self.base, seedMode="code", code="jungle-7p-174-x2"), "out", "ts")
        self.assertEqual(a[a.index("--code") + 1], "jungle-7p-174-x2")
        self.assertNotIn("--players", a)

    def test_rejects_bad_settings(self):
        for bad in (dict(players=[]), dict(players=[9]), dict(tileset="install"), dict(naturalWall="lava"),
                    dict(name="{nope}"), dict(seedMode="exact", seed=" "), dict(seedMode="code", code="hello")):
            with self.subTest(**{k: str(v) for k, v in bad.items()}):
                with self.assertRaises(ValueError):
                    U.build_args(dict(self.base, **bad), "out", "ts")


class Dropped(unittest.TestCase):
    def test_files_and_folders(self):
        with tempfile.TemporaryDirectory() as src, tempfile.TemporaryDirectory() as dest:
            os.makedirs(os.path.join(src, "with space", "TileSet"))
            for ext in U.EXTS:
                with open(os.path.join(src, "with space", "TileSet", f"Badlands.{ext}"), "wb") as f:
                    f.write(b"b" + ext.encode())
            single = os.path.join(src, "ICE.CV5")
            with open(single, "wb") as f:
                f.write(b"ice")
            other = os.path.join(src, "readme.txt")
            with open(other, "w") as f:
                f.write("x")
            copied, already, skipped, hints = U.add_paths([os.path.join(src, "with space"), single, other], dest)
            self.assertEqual(len(copied), 6)
            self.assertIn("ice.cv5", copied)
            self.assertEqual(skipped, ["readme.txt"])
            self.assertTrue(U.tileset_state(dest)["badlands"]["complete"])
            empty = os.path.join(src, "empty")
            os.makedirs(empty)
            self.assertEqual(U.add_paths([empty], dest)[3], [U.no_files_hint(empty)])


class Display(unittest.TestCase):
    def test_preview_texts(self):
        n, d, err = U.preview_texts("Kurse {players}p #{seed}", "Rush {rush}.", True)
        self.assertEqual((n, err), ("Kurse 6p #20", ""))
        self.assertTrue(d.startswith("Rush 171.") and "jungle-6p-20-x2" in d)
        self.assertEqual(U.preview_texts("x", "y {code}", True)[1], "y jungle-6p-20-x2")
        self.assertIn("unknown placeholder", U.preview_texts("{oops}", "", False)[2])

    def test_progress_summary(self):
        log = ["7 players (256x256, Jungle, 3 bases each), seeds 1-300:",
               "  seed 1: rejected - no room", "  seed 2: ok, rush 180 tiles, spread 12.5%  (9s)",
               "  seed 3: ok, rush 175 tiles, spread 7.5%  (9s)", "  kept jungle-7p-3: rush 175 tiles"]
        self.assertEqual(U.summarize(log), ("7", 3, 7.5, 1))


if __name__ == "__main__":
    unittest.main()

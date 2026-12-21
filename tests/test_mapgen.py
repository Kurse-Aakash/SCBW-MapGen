"""Tests for bw_mapgen.py.

    python -m unittest discover -s tests -v       (or: python -m pytest)

The layout, seed and file-format tests need only numpy/scipy/Pillow. The full-map tests
also need the Jungle tileset files in ./tileset (see tileset/README.md) and are skipped
without them.

The FINGERPRINT values pin the exact output of GENERATOR_VERSION. If you change the
generator on purpose, bump GENERATOR_VERSION and update them; if they change by accident,
something altered maps that should have stayed the same.
"""
import contextlib
import hashlib
import io
import os
import struct
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import bw_mapgen as G  # noqa: E402

TILESETS = os.path.join(os.path.dirname(HERE), "tileset")
HAVE_JUNGLE = all(os.path.exists(os.path.join(TILESETS, f"jungle.{e}"))
                  for e in ("cv5", "vf4", "vr4", "vx4ex", "wpe"))

FINGERPRINT_VERSION = "2.2"
LAYOUT_FINGERPRINTS = {(3, 11, 0): "956b51c81b8115f3", (2, 2, 0): "56d6ad5eda59e8a7",
                       (8, 1, 0): "7f3dd1ad6a30fe59"}
CHK_FINGERPRINT = {(3, 11): "ea00352930869c9b"}


def layout_fingerprint(m):
    h = hashlib.sha256()
    for o in sorted((o.kind, o.x, o.y, o.owner or 0) for o in m.objects):
        h.update(repr(o).encode())
    for k in ("cliffs", "ramps", "high_ground", "water", "island"):
        h.update(repr(sorted(getattr(m, k))).encode())
    return h.hexdigest()[:16]


class Seeds(unittest.TestCase):
    def test_seed_value(self):
        self.assertEqual(G.seed_value(42), 42)
        self.assertEqual(G.seed_value("42"), 42)
        self.assertEqual(G.seed_value("volcano"), G.seed_value("volcano"))
        self.assertNotEqual(G.seed_value("volcano"), G.seed_value("Volcano"))

    def test_streams_are_independent(self):
        self.assertEqual(G.stream(7, 42, "features"), G.stream(7, 42, "features"))
        self.assertNotEqual(G.stream(7, 42, "features"), G.stream(7, 42, "thirds"))
        self.assertNotEqual(G.stream(7, 42, "features"), G.stream(6, 42, "features"))

    def test_map_codes_round_trip(self):
        for args in (("jungle", 7, 42, 0, None), ("jungle", 7, 42, 2, None),
                     ("badlands", 4, "dusty-road", 1, "moat"), ("ice", 2, "x7", 0, "lake"),
                     ("ice", 2, "x7", 0, None), ("desert", 5, "sea-moat", 2, None)):
            code = G.map_code(*args)
            back = G.parse_code(code)
            self.assertEqual((back["tileset"], back["players"], str(back["seed"]), back["expansions"], back["wall"]),
                             (args[0], args[1], str(args[2]), args[3], args[4]), code)
        self.assertEqual(G.map_code("jungle", 7, 174, 2, None), "jungle-7p-174-x2")   # codes on 2.x maps
        self.assertEqual(G.map_code("ice", 2, "x7", 0, "lake"), "ice-2p-x7~lake")
        with self.assertRaises(ValueError):
            G.parse_code("not-a-code")


class Layout(unittest.TestCase):
    def test_version_matches_fingerprints(self):
        self.assertEqual(G.GENERATOR_VERSION, FINGERPRINT_VERSION,
                         "GENERATOR_VERSION changed: rebuild the fingerprints in this file")

    def test_layouts_are_reproducible(self):
        for (n, seed, e), want in LAYOUT_FINGERPRINTS.items():
            with self.subTest(players=n, seed=seed, expansions=e):
                self.assertEqual(layout_fingerprint(G.Builder(n, seed, e).build()), want)

    def test_layout_is_symmetric(self):
        m = G.Builder(3, 11).build()
        starts = [o for o in m.objects if o.kind == "start_location"]
        nats = [o for o in m.objects if o.kind == "natural"]
        self.assertEqual(len(starts), 3)
        self.assertEqual(len(nats), 3)
        d = [((o.x + 2 - m.width / 2) ** 2 + (o.y + 1.5 - m.height / 2) ** 2) ** 0.5 for o in starts]
        self.assertLessEqual(max(d) - min(d), 1.5, "mains should sit at the same distance from the centre")

    def test_expansions_add_to_the_same_map(self):
        key = lambda m: sorted((o.kind, o.x, o.y) for o in m.objects
                               if o.kind in ("start_location", "natural", "third"))
        for seed in range(1, 12):
            try:
                a, b = G.Builder(6, seed, 0).build(), G.Builder(6, seed, 1).build()
            except G.Reject:
                continue
            self.assertEqual(key(a), key(b))
            self.assertEqual(sum(o.kind == "fourth" for o in b.objects), 6)
            return
        self.skipTest("no seed in 1-11 built both ways")


class Names(unittest.TestCase):
    def test_a_better_map_takes_the_name_of_the_one_it_replaces(self):
        """search keeps the best maps; a better one found later must not end up as "Name 2"."""
        def fake_results(tasks, jobs, init_args):
            for (n, sd, _), spread in zip(tasks, (9.0, 5.0)):
                yield dict(seed=sd, ok=True, spread=spread, rush=100, t=0, map=(mock.Mock(width=128, walls=[]), None, {}, {}))

        def fake_save(P, art, out, n, seed, m, r, style, stats, code):
            base, suffix = G.map_file_base(out, n, "Kurse's Jungle")
            for ext in ("scm", "png"):
                open(f"{base}.{ext}", "w").close()
            return [f"{base}.scm", f"{base}.png"], "Kurse's Jungle" + suffix, ""

        class P:
            name, folder = "jungle", ""
        with tempfile.TemporaryDirectory() as out, \
                mock.patch.object(G, "_results_in_order", fake_results), \
                mock.patch.object(G, "save_map", fake_save), \
                mock.patch.object(G, "map_code", lambda *a: "c"):
            good = G.search(P, None, out, 2, [1, 2], keep=1, target=0, log=lambda *a: None)
            self.assertEqual([g[1] for g in good], [2])
            self.assertEqual(good[0][2]["name"], "Kurse's Jungle")
            self.assertEqual(sorted(os.listdir(out)), ["(2)Kurse's Jungle.png", "(2)Kurse's Jungle.scm"])

    def test_typed_text_is_kept(self):
        self.assertEqual(G.fill_template("{players}p {nope} }{ {{x}}", players=4), "4p {nope} }{ {x}")
        self.assertEqual(G.fill_template("-=Kurse=-"), "-=Kurse=-")

    def test_place_names_are_fixed_by_seed(self):
        self.assertEqual(G.place_name(4, 7), G.place_name(4, 7))
        self.assertIn(G.place_name(4, 7), G.PLACE_NAMES)
        self.assertGreater(len({G.place_name(4, s) for s in range(40)}), 15)

    def test_file_names(self):
        self.assertEqual(G.map_file_stem(4, "Lost Temple"), "(4)Lost Temple")
        self.assertEqual(G.map_file_stem(2, 'v1/2? "Kurse": <x>|*.'), "(2)v12 Kurse x")
        self.assertEqual(G.map_file_stem(3, "///"), "(3)Map")
        with tempfile.TemporaryDirectory() as d:
            base, suffix = G.map_file_base(d, 4, "Ashvale")
            self.assertEqual((os.path.basename(base), suffix), ("(4)Ashvale", ""))
            open(base + ".scm", "w").close()
            base, suffix = G.map_file_base(d, 4, "Ashvale")
            self.assertEqual((os.path.basename(base), suffix), ("(4)Ashvale 2", " 2"))


class FileFormat(unittest.TestCase):
    def test_mpq_holds_a_chk(self):
        m = G.TileMap(64, 64)
        m.place("start_location", 10, 10, 1)
        m.place("start_location", 50, 50, 2)
        with contextlib.redirect_stdout(io.StringIO()):
            chk = G.build_chk(m, name="test", fmt="scm")
        mpq = G.build_mpq({"staredit\\scenario.chk": chk, "(listfile)": b"staredit\\scenario.chk\r\n"})
        self.assertEqual(mpq[:4], b"MPQ\x1a")
        self.assertIn(chk, mpq)                 # files are stored uncompressed
        names, i = [], 0
        while i < len(chk):
            names.append(chk[i:i + 4])
            i += 8 + struct.unpack_from("<I", chk, i + 4)[0]
        for sec in (b"VER ", b"DIM ", b"ERA ", b"MTXM", b"UNIT", b"STR ", b"MRGN", b"OWNR"):
            self.assertIn(sec, names)


@unittest.skipUnless(HAVE_JUNGLE, "needs the Jungle tileset files in ./tileset")
class FullMap(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.P = G.Palette("jungle", TILESETS)
        cls.P.find_ramps(log=lambda *a: None)

    def test_map_passes_and_is_reproducible(self):
        m, r, style, problems, stats = G.make_map(3, 11, palette=self.P)
        self.assertEqual(problems, [])
        self.assertEqual(stats["walled naturals"], 3)
        with contextlib.redirect_stdout(io.StringIO()):
            chk = G.build_chk(m, name="t", description="t", fmt="scm", terrain=r)
        self.assertEqual(hashlib.sha256(chk).hexdigest()[:16], CHK_FINGERPRINT[(3, 11)])


if __name__ == "__main__":
    unittest.main()

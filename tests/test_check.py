"""Tests for the built-in setup check (bw_mapgen.py --check)."""
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
import bw_mapgen as G  # noqa: E402


class InstallHints(unittest.TestCase):
    def test_tkinter_package_matches_the_python(self):
        # Enterprise Linux 9: python3 -> python3.12 needs python3.12-tkinter, not python3-tkinter
        hints = G.install_hints("dnf", "python3.12", [], True)
        self.assertEqual(hints[0], "sudo dnf install python3.12-tkinter")
        self.assertIn("--disablerepo", hints[1])
        self.assertEqual(G.install_hints("dnf", "python3", [], True)[0], "sudo dnf install python3-tkinter")
        # Debian/Ubuntu: /usr/bin/python3.12 belongs to python3.12-minimal
        self.assertEqual(G.install_hints("apt", "python3.12-minimal", [], True)[0], "sudo apt install python3.12-tk")
        self.assertEqual(G.install_hints("apt", "python3-minimal", [], True)[0], "sudo apt install python3-tk")
        self.assertEqual(G.install_hints("pacman", "python", [], True)[0], "sudo pacman -S tk")

    def test_python_not_from_a_package(self):
        hints = G.install_hints("apt", "", [], True)
        self.assertTrue(any("isn't from a system package" in h for h in hints))
        self.assertTrue(any("uv venv --managed-python" in h for h in hints))

    def test_pip_packages(self):
        hints = G.install_hints("dnf", "python3.12", ["tkinterdnd2"], False, "python3")
        self.assertEqual(len(hints), 2)
        self.assertTrue(hints[0].startswith("python3 -m pip install --user tkinterdnd2"))
        self.assertEqual(G.install_hints("apt", "python3", [], False), [])


class BundledX11(unittest.TestCase):
    class FakeRoot:
        def __init__(self, system):
            self.tk = self
            self.system = system

        def call(self, *args):
            return self.system

    def test_only_x11_can_clash(self):
        self.assertFalse(G.tk_bundles_x11(self.FakeRoot("win32")))
        self.assertFalse(G.tk_bundles_x11(self.FakeRoot("aqua")))

    @unittest.skipUnless(os.path.exists("/proc/self/maps"), "Linux only")
    def test_x11_without_a_system_libx11(self):
        with open("/proc/self/maps") as f:
            loaded = any("/libX11.so" in line for line in f)
        self.assertEqual(G.tk_bundles_x11(self.FakeRoot("x11")), not loaded)


class Check(unittest.TestCase):
    def test_report(self):
        with tempfile.TemporaryDirectory() as d:
            for e in G.TILESET_EXTS:
                open(os.path.join(d, f"ice.{e}"), "wb").close()
            open(os.path.join(d, "jungle.cv5"), "wb").close()
            r = G.check_environment(d)
        self.assertTrue(r["generator_ready"])               # the tests themselves need numpy/scipy/Pillow
        self.assertEqual(r["tilesets"], ["ice"])
        text = G.format_check(r)
        self.assertIn("✔ ice ready", text)
        self.assertIn("jungle: 1 of 5 files", text)
        self.assertNotIn("\x1b[", text)                       # no colour codes unless asked

    def test_command_line(self):
        out = subprocess.run([sys.executable, os.path.join(ROOT, "bw_mapgen.py"), "--check"],
                             capture_output=True, text=True)
        self.assertIn("Generator (bw_mapgen.py)", out.stdout)
        self.assertEqual(out.returncode, 0 if G.check_environment()["app_ready"] else 1)


if __name__ == "__main__":
    unittest.main()

"""Tests for the parts that need no Windows machine. Run: python -m unittest discover tests"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import pup_finder as pf  # noqa: E402


class DefinitionTests(unittest.TestCase):
    def test_shipped_file_matches_built_in_defaults(self):
        with open(pf.DEFINITIONS_FILE, encoding="utf-8-sig") as handle:
            shipped = pf.parse_definitions(handle.read())
        self.assertEqual(shipped, pf.parse_definitions(pf.DEFAULT_DEFINITIONS))
        self.assertEqual(shipped.warnings, ())

    def test_bad_lines_become_warnings(self):
        defs = pf.parse_definitions("folder: x\n[Demo]\ncolour: red\nfolder\n")
        self.assertEqual(len(defs.warnings), 3)


class MatchingTests(unittest.TestCase):
    def setUp(self):
        self.products = {p.name: p for p in pf.DEFS.products}

    def test_separators_and_case_are_ignored(self):
        wave = self.products["Wave Browser"]
        for name in ("Wave Browser - 2026.exe", "Setup_WaveBrowser (1).exe",
                     "wave-browser.msi.crdownload"):
            self.assertTrue(wave.matches_installer(name), name)

    def test_unrelated_files_do_not_match(self):
        for name in ("Trailblazer.docx", "chrome_installer.exe", "shift schedule.xlsx"):
            hits = [p.name for p in pf.DEFS.products if p.matches_installer(name)]
            self.assertEqual(hits, [], name)

    def test_registry_text(self):
        self.assertEqual(pf.product_for_registry_text("OneStart.ai Updater"), "OneStart")
        self.assertIsNone(pf.product_for_registry_text("Microsoft Edge"))


class MachineNameTests(unittest.TestCase):
    def test_accepts_host_and_rejects_injection(self):
        self.assertEqual(pf.normalize_machine(r" \\DEMO-PC01 "), "DEMO-PC01")
        for bad in ("", "pc name", "pc'; calc", r"pc\c$"):
            with self.assertRaises(ValueError):
                pf.normalize_machine(bad)


class ProfileScanTests(unittest.TestCase):
    def test_finds_folder_executable_and_installer(self):
        with tempfile.TemporaryDirectory() as root:
            app = os.path.join(root, "AppData", "Local", "OneStart.ai", "bin")
            downloads = os.path.join(root, "Downloads", "sub")
            os.makedirs(app)
            os.makedirs(downloads)
            for path in (os.path.join(app, "onestart.exe"),
                         os.path.join(downloads, "Wave Browser.exe"),
                         os.path.join(downloads, "notes.txt")):
                open(path, "w").close()

            original = pf.DEFS
            # Use the local separator so the test also runs outside Windows.
            pf.DEFS = pf.parse_definitions(
                pf.DEFAULT_DEFINITIONS.replace("AppData\\Local\n", os.path.join("AppData", "Local") + "\n")
            )
            try:
                findings, _, _ = pf.scan_profile("demo", root)
            finally:
                pf.DEFS = original

        self.assertEqual(
            sorted((f.product, f.kind) for f in findings),
            [("OneStart", pf.KIND_EXECUTABLE), ("OneStart", pf.KIND_FOLDER),
             ("Wave Browser", pf.KIND_INSTALLER)],
        )


if __name__ == "__main__":
    unittest.main()

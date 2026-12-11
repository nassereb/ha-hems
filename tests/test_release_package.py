"""Verify that Marketplace releases contain runtime files, not repository/private files."""

import json
from pathlib import Path
import tempfile
import unittest
import zipfile

from scripts.package_release import build, PACKAGES, ROOT_MODULES

ROOT = Path(__file__).resolve().parents[1]


class ReleasePackageTests(unittest.TestCase):
    def test_real_package_has_runtime_modules_and_no_repository_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "hems.zip"
            version = build(ROOT, output)
            with zipfile.ZipFile(output) as archive:
                names = set(archive.namelist())
                self.assertIsNone(archive.testzip())
                self.assertEqual(json.loads(archive.read("manifest.json"))["version"], version)
                for module in ROOT_MODULES:
                    self.assertIn(module, names)
                for package in ("control", "models", "planning", "telemetry"):
                    self.assertIn(f"{package}/__init__.py", names)
                self.assertIn("brand/icon.png", names)
                self.assertIn("translations/en.json", names)
                self.assertFalse(any(name.startswith(("tests/", "scripts/", ".git", "hems/"))
                                     or "__pycache__" in name or name.endswith(".pyc")
                                     for name in names))

    def test_tag_must_match_manifest(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "hems.zip"
            with self.assertRaisesRegex(ValueError, "must match"):
                build(ROOT, output, "99.99.99")
            self.assertFalse(output.exists())

    def test_missing_runtime_file_fails_before_producing_archive(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name in ("manifest.json", "hacs.json"):
                (root / name).write_bytes((ROOT / name).read_bytes())
            for package in PACKAGES:
                (root / package).mkdir()
                (root / package / "__init__.py").write_text("")
            with self.assertRaisesRegex(ValueError, "Missing integration file"):
                build(root, root / "hems.zip")
            self.assertFalse((root / "hems.zip").exists())


if __name__ == "__main__":
    unittest.main()

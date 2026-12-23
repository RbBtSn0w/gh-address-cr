import json
import re
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

from scripts import build_antigravity_plugin as builder
from tests.helpers import ROOT

ANTIGRAVITY_BUILDER = ROOT / "scripts" / "build_antigravity_plugin.py"
PYPROJECT = ROOT / "pyproject.toml"


def _pyproject_version() -> str:
    match = re.search(r'^version = "([^"]+)"$', PYPROJECT.read_text(encoding="utf-8"), re.MULTILINE)
    if not match:
        raise AssertionError("pyproject.toml version not found")
    return match.group(1)


class AntigravityPluginPackagingTest(unittest.TestCase):
    def build_generated_payload(self) -> tuple[tempfile.TemporaryDirectory[str], Path]:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        payload_root = Path(temp_dir.name) / "gh-address-cr"
        result = subprocess.run(
            [sys.executable, "-m", "scripts.build_antigravity_plugin", "--output", str(payload_root)],
            text=True,
            capture_output=True,
            cwd=ROOT,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return temp_dir, payload_root

    def test_manifest_matches_antigravity_contract(self) -> None:
        _, payload_root = self.build_generated_payload()
        manifest = json.loads((payload_root / "plugin.json").read_text(encoding="utf-8"))

        self.assertTrue(set(manifest.keys()).issubset(builder.ALLOWED_TOP_LEVEL_KEYS))
        self.assertTrue(builder.REQUIRED_TOP_LEVEL_KEYS.issubset(manifest.keys()))
        self.assertEqual(manifest["name"], "gh-address-cr")
        self.assertEqual(manifest["displayName"], "GH Address CR")
        self.assertEqual(manifest["version"], _pyproject_version())
        self.assertEqual(manifest["logo"], "assets/logo.png")
        self.assertEqual(len(manifest["suggestedPrompts"]), 3)
        self.assertTrue((payload_root / manifest["logo"]).is_file())
        self.assertTrue((payload_root / "README.md").is_file())
        self.assertTrue((payload_root / "LICENSE").is_file())
        self.assertEqual((payload_root / "LICENSE").read_bytes(), (ROOT / "LICENSE").read_bytes())
        self.assertTrue((payload_root / "skills" / "gh-address-cr" / "SKILL.md").is_file())
        self.assertFalse((payload_root / ".codex-plugin").exists())

    def test_check_and_archive_are_deterministic(self) -> None:
        check_result = subprocess.run(
            [sys.executable, "-m", "scripts.build_antigravity_plugin", "--check"],
            text=True,
            capture_output=True,
            cwd=ROOT,
        )
        self.assertEqual(check_result.returncode, 0, check_result.stderr)

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            archives = [root / "first.zip", root / "second.zip"]
            for archive in archives:
                result = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "scripts.build_antigravity_plugin",
                        "--output",
                        str(root / "payload"),
                        "--archive",
                        str(archive),
                    ],
                    text=True,
                    capture_output=True,
                    cwd=ROOT,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(archives[0].read_bytes(), archives[1].read_bytes())
            with zipfile.ZipFile(archives[0]) as archive:
                names = archive.namelist()
                self.assertEqual(names, sorted(names))
                self.assertIn("gh-address-cr/plugin.json", names)
                self.assertIn("gh-address-cr/README.md", names)
                self.assertIn("gh-address-cr/assets/logo.png", names)
                self.assertIn("gh-address-cr/skills/gh-address-cr/SKILL.md", names)

    def test_validate_manifest_rejects_unknown_top_level_fields(self) -> None:
        bad_manifest = dict(builder.manifest())
        bad_manifest["$schema"] = "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"
        with self.assertRaises(ValueError):
            builder.validate_manifest_structure(bad_manifest, _pyproject_version())


if __name__ == "__main__":
    unittest.main()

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

    def test_cli_supports_external_source_and_version_override(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            skill_dir = root / "skill"
            skill_dir.mkdir()
            skill_md = "---\nname: gh-address-cr\ndescription: Synthetic skill.\n---\n# Synthetic\n"
            (skill_dir / "SKILL.md").write_text(skill_md, encoding="utf-8")
            assets_dir = root / "assets"
            assets_dir.mkdir()
            (assets_dir / "logo.png").write_bytes((ROOT / "assets" / "plugin" / "logo.png").read_bytes())
            license_path = root / "LICENSE"
            license_path.write_text("MIT License (fixture)\n", encoding="utf-8")
            output_dir = root / "out" / "gh-address-cr"
            archive_path = root / "out" / "gh-address-cr.zip"

            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "scripts.build_antigravity_plugin",
                    "--source-root",
                    str(skill_dir),
                    "--assets-root",
                    str(assets_dir),
                    "--license",
                    str(license_path),
                    "--version",
                    "9.8.7",
                    "--output",
                    str(output_dir),
                    "--archive",
                    str(archive_path),
                ],
                text=True,
                capture_output=True,
                cwd=ROOT,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            manifest = json.loads((output_dir / "plugin.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["version"], "9.8.7")
            self.assertEqual((output_dir / "skills" / "gh-address-cr" / "SKILL.md").read_text(encoding="utf-8"), skill_md)
            self.assertEqual((output_dir / "LICENSE").read_text(encoding="utf-8"), "MIT License (fixture)\n")
            self.assertTrue(archive_path.is_file())
            with zipfile.ZipFile(archive_path) as archive:
                archived_manifest = json.loads(archive.read("gh-address-cr/plugin.json").decode("utf-8"))
                self.assertEqual(archived_manifest["version"], "9.8.7")
                self.assertEqual(archive.read("gh-address-cr/LICENSE").decode("utf-8"), "MIT License (fixture)\n")

            for bad_version in ("v9.8.7", "9.8.7\n"):
                invalid = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "scripts.build_antigravity_plugin",
                        "--version",
                        bad_version,
                        "--check",
                    ],
                    text=True,
                    capture_output=True,
                    cwd=ROOT,
                )
                self.assertNotEqual(invalid.returncode, 0)
                self.assertIn("X.Y.Z", invalid.stderr)

            # Output overlapping external source directory must fail without deleting inputs.
            overlap_output = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "scripts.build_antigravity_plugin",
                    "--source-root",
                    str(skill_dir),
                    "--assets-root",
                    str(assets_dir),
                    "--license",
                    str(license_path),
                    "--version",
                    "9.8.7",
                    "--output",
                    str(root),
                ],
                text=True,
                capture_output=True,
                cwd=ROOT,
            )
            self.assertNotEqual(overlap_output.returncode, 0)
            self.assertTrue((skill_dir / "SKILL.md").is_file())

            # Archive overwriting an external input file must fail without modifying it.
            overlap_archive = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "scripts.build_antigravity_plugin",
                    "--source-root",
                    str(skill_dir),
                    "--assets-root",
                    str(assets_dir),
                    "--license",
                    str(license_path),
                    "--version",
                    "9.8.7",
                    "--output",
                    str(root / "safe-out"),
                    "--archive",
                    str(license_path),
                ],
                text=True,
                capture_output=True,
                cwd=ROOT,
            )
            self.assertNotEqual(overlap_archive.returncode, 0)
            self.assertEqual(license_path.read_text(encoding="utf-8"), "MIT License (fixture)\n")

    def test_build_payload_preserves_prerelease_project_version_without_override(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            pyproject = root / "pyproject.toml"
            pyproject.write_text('[project]\nname = "gh-address-cr"\nversion = "1.2.3rc1"\n', encoding="utf-8")
            payload = root / "gh-address-cr"
            builder.build_payload(payload, pyproject_path=pyproject)
            manifest = json.loads((payload / "plugin.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["version"], "1.2.3rc1")


if __name__ == "__main__":
    unittest.main()

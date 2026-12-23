import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from scripts import build_antigravity_plugin as builder
from scripts.release import antigravity_plugin_release as publisher


def _init_bare_and_repo(root: Path) -> tuple[Path, Path]:
    bare = root / "remote.git"
    repo = root / "repo"
    subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "remote", "add", "origin", str(bare)], cwd=repo, check=True, capture_output=True)
    return bare, repo


def _build_fixture_payload(root: Path, version: str, *, extra_readme: str = "") -> Path:
    payload = root / f"payload-{version}-{abs(hash(extra_readme))}"
    pyproject = root / f"pyproject-{version}.toml"
    pyproject.write_text(f'[project]\nname = "gh-address-cr"\nversion = "{version}"\n', encoding="utf-8")
    builder.build_payload(payload, pyproject_path=pyproject)
    if extra_readme:
        readme = payload / "README.md"
        readme.write_text(readme.read_text(encoding="utf-8") + extra_readme, encoding="utf-8")
    return payload


class AntigravityPluginReleaseTest(unittest.TestCase):
    def test_publish_create_noop_advance_superseded_and_divergent(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            _, repo = _init_bare_and_repo(root)

            v1 = _build_fixture_payload(root, "1.0.0")
            created = publisher.publish(v1, repo_root=repo, branch="antigravity-marketplace", source_ref="v1.0.0")
            self.assertEqual(created["action"], "create")
            self.assertTrue(created["published"])
            self.assertIn("commit", created)

            noop = publisher.publish(v1, repo_root=repo, branch="antigravity-marketplace", source_ref="v1.0.0")
            self.assertEqual(noop["action"], "noop")
            self.assertFalse(noop["published"])

            v1_divergent = _build_fixture_payload(root, "1.0.0", extra_readme="\nExtra change.\n")
            with self.assertRaisesRegex(ValueError, "Divergent snapshot"):
                publisher.publish(v1_divergent, repo_root=repo, branch="antigravity-marketplace", source_ref="v1.0.0")

            v2 = _build_fixture_payload(root, "1.0.1")
            advanced = publisher.publish(v2, repo_root=repo, branch="antigravity-marketplace", source_ref="v1.0.1")
            self.assertEqual(advanced["action"], "advance")
            self.assertTrue(advanced["published"])
            self.assertNotEqual(advanced["commit"], created["commit"])

            superseded = publisher.publish(v1, repo_root=repo, branch="antigravity-marketplace", source_ref="v1.0.0")
            self.assertEqual(superseded["action"], "superseded")
            self.assertFalse(superseded["published"])

            # Verify remote branch contains exact v2 manifest and LICENSE.
            check_dir = root / "check"
            subprocess.run(
                ["git", "clone", "--branch", "antigravity-marketplace", str(root / "remote.git"), str(check_dir)],
                check=True,
                capture_output=True,
            )
            manifest = json.loads((check_dir / "plugin.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["version"], "1.0.1")
            self.assertTrue((check_dir / "LICENSE").is_file())

    def test_publish_rejects_mismatched_expected_version(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            _, repo = _init_bare_and_repo(root)
            v1 = _build_fixture_payload(root, "1.0.0")
            with self.assertRaisesRegex(ValueError, "does not match expected release version"):
                publisher.publish(
                    v1,
                    repo_root=repo,
                    branch="antigravity-marketplace",
                    source_ref="v1.0.1",
                    expected_version="1.0.1",
                )


if __name__ == "__main__":
    unittest.main()

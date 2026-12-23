"""Unit tests for scripts/ci_changes.py tiered CI path classification."""

from __future__ import annotations

import ast
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from scripts import ci_changes
from tests.helpers import ROOT

SCRIPT = ROOT / "scripts" / "ci_changes.py"


def _run_cli(*args: str, cwd: Path = ROOT) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )


def _git(repo: Path, *args: str) -> None:
    completed = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {completed.stderr}")


def _init_git_repo(repo: Path) -> None:
    _git(repo, "init")
    _git(repo, "config", "user.email", "ci-test@example.com")
    _git(repo, "config", "user.name", "CI Test")


class CiChangesTests(unittest.TestCase):
    def test_constants_and_stdlib_only_imports(self):
        self.assertEqual(ci_changes.PRIMARY_PYTHON_VERSION, "3.13")
        self.assertEqual(ci_changes.FULL_PYTHON_VERSIONS, ["3.12", "3.13", "3.14"])

        tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        self.assertTrue(imported <= set(sys.stdlib_module_names), imported - set(sys.stdlib_module_names))

    def test_docs_contracts_and_issue_template(self):
        for path in (
            "docs/github-actions.md",
            "README.md",
            "AGENTS.md",
            "CONTRIBUTING.md",
            "CHANGELOG.md",
            "PRIVACY.md",
            "SECURITY.md",
            "TERMS.md",
            ".github/ISSUE_TEMPLATE/ai-agent-feedback.md",
        ):
            with self.subTest(path=path):
                out = ci_changes.classify_changes("pull_request", [path])
                self.assertNotIn("should_run", out)
                self.assertEqual(out["docs_website"], "true")
                self.assertEqual(out["docs_contracts"], "true")
                self.assertEqual(out["python"], "false")
                self.assertEqual(out["otel"], "false")
                self.assertEqual(out["skill_plugin"], "false")
                self.assertEqual(out["release"], "false")
                self.assertEqual(out["full_matrix"], "false")
                self.assertEqual(json.loads(out["python_versions"]), ["3.13"])

    def test_website_only_skips_docs_contracts_and_heavy_lanes(self):
        for path in (
            "website/src/pages/index.astro",
            "LICENSE",
            ".vscode/settings.json",
            ".github/PULL_REQUEST_TEMPLATE/pull_request_template.md",
            "NOTES.md",
        ):
            with self.subTest(path=path):
                out = ci_changes.classify_changes("pull_request", [path])
                self.assertEqual(out["docs_website"], "true")
                self.assertEqual(out["docs_contracts"], "false")
                self.assertEqual(out["python"], "false")
                self.assertEqual(out["otel"], "false")
                self.assertEqual(out["skill_plugin"], "false")
                self.assertEqual(out["release"], "false")

    def test_mixed_docs_and_src_enables_python_and_docs(self):
        out = ci_changes.classify_changes("pull_request", ["docs/github-actions.md", "src/gh_address_cr/cli.py"])
        self.assertEqual(out["docs_website"], "true")
        self.assertEqual(out["docs_contracts"], "true")
        self.assertEqual(out["python"], "true")
        self.assertEqual(out["otel"], "false")
        self.assertEqual(out["full_matrix"], "false")

    def test_skill_only_does_not_trigger_docs_or_python(self):
        for path in ("skill/SKILL.md", "skill/references/cr-triage-checklist.md", "assets/plugin/icon.png", ".agents/plugins/marketplace.json"):
            with self.subTest(path=path):
                out = ci_changes.classify_changes("pull_request", [path])
                self.assertEqual(out["skill_plugin"], "true")
                self.assertEqual(out["docs_website"], "false")
                self.assertEqual(out["docs_contracts"], "false")
                self.assertEqual(out["python"], "false")
                self.assertEqual(out["otel"], "false")
                self.assertEqual(out["release"], "false")

    def test_otel_paths_are_classified_correctly(self):
        otel_paths = (
            "tests/core/test_otel_semconv.py",
            "tests/core/test_telemetry.py",
            "tests/test_invocation_kind.py",
            "tests/test_compare_telemetry_by_runtime.py",
            "tests/test_command_runner_otel_span.py",
            "tests/test_command_reason_code_telemetry.py",
            "tests/test_runtime_packaging.py",
            "tests/test_otel_telemetry.py",
            "src/gh_address_cr/otel_tracing.py",
            "src/gh_address_cr/core/otel_semconv.py",
            "src/gh_address_cr/core/telemetry.py",
            "src/gh_address_cr/core/host_telemetry/exporter.py",
            "scripts/otel_min_constraints.py",
            "scripts/release/homebrew_support.py",
        )
        for path in otel_paths:
            with self.subTest(path=path):
                out = ci_changes.classify_changes("pull_request", [path])
                self.assertEqual(out["otel"], "true")
                self.assertEqual(out["python"], "true")

    def test_pyproject_toml_enables_full_matrix(self):
        out = ci_changes.classify_changes("pull_request", ["pyproject.toml"])
        self.assertEqual(out["python"], "true")
        self.assertEqual(out["otel"], "true")
        self.assertEqual(out["skill_plugin"], "true")
        self.assertEqual(out["full_matrix"], "true")
        self.assertEqual(json.loads(out["python_versions"]), ["3.12", "3.13", "3.14"])

    def test_release_files_routing(self):
        pure_release = (
            "package.json",
            "package-lock.json",
            "release.config.cjs",
            ".github/release-train/sync.mjs",
            ".github/release-train.json",
            ".github/actions/setup/action.yml",
            ".github/workflows/release.yml",
        )
        for path in pure_release:
            with self.subTest(path=path):
                out = ci_changes.classify_changes("pull_request", [path])
                self.assertEqual(out["release"], "true")
                self.assertEqual(out["python"], "false")

        shared_release_python = (
            ".github/workflows/pr-preview.yml",
            "scripts/release/pr_preview.py",
            "tests/test_pr_preview.py",
            "tests/test_actions_consolidation.py",
            "tests/release_ci.test.mjs",
        )
        for path in shared_release_python:
            with self.subTest(path=path):
                out = ci_changes.classify_changes("pull_request", [path])
                self.assertEqual(out["release"], "true")
                self.assertEqual(out["python"], "true")

    def test_unknown_root_file_fails_safe_to_python(self):
        for path in (".gitignore", "Makefile", "custom.toml", ".github/CODEOWNERS"):
            with self.subTest(path=path):
                out = ci_changes.classify_changes("pull_request", [path])
                self.assertEqual(out["python"], "true")
                self.assertEqual(out["docs_website"], "false")
                self.assertEqual(out["docs_contracts"], "false")

    def test_push_and_schedule_force_full_matrix_without_git(self):
        for event in ("push", "schedule"):
            with self.subTest(event=event):
                result = _run_cli("--event", event)
                self.assertEqual(result.returncode, 0, result.stderr)
                out = json.loads(result.stdout)
                self.assertNotIn("should_run", out)
                for key in ("docs_website", "docs_contracts", "python", "otel", "skill_plugin", "release", "full_matrix"):
                    self.assertEqual(out[key], "true", key)
                self.assertEqual(json.loads(out["python_versions"]), ["3.12", "3.13", "3.14"])

    def test_full_matrix_label_flag_variants_and_github_output(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp = Path(tmp_dir)
            files_file = tmp / "files.txt"
            files_file.write_text("docs/guide.md\n", encoding="utf-8")
            github_output = tmp / "github_output.txt"

            for args, expected_full in (
                (["--files-file", str(files_file)], "false"),
                (["--files-file", str(files_file), "--full-matrix-label"], "true"),
                (["--files-file", str(files_file), "--full-matrix-label", "true"], "true"),
                (["--files-file", str(files_file), "--full-matrix-label", "false"], "false"),
            ):
                with self.subTest(args=args):
                    github_output.write_text("", encoding="utf-8")
                    result = _run_cli("--event", "pull_request", *args, "--github-output", str(github_output))
                    self.assertEqual(result.returncode, 0, result.stderr)
                    out = json.loads(result.stdout)
                    self.assertEqual(out["full_matrix"], expected_full)
                    expected_versions = ["3.12", "3.13", "3.14"] if expected_full == "true" else ["3.13"]
                    self.assertEqual(json.loads(out["python_versions"]), expected_versions)

                    written = dict(
                        line.split("=", 1) for line in github_output.read_text(encoding="utf-8").splitlines()
                    )
                    self.assertEqual(written, out)

            bad = _run_cli("--event", "pull_request", "--files-file", str(files_file), "--full-matrix-label", "maybe")
            self.assertNotEqual(bad.returncode, 0)

    def test_git_diff_handles_renames_spaces_and_non_ascii(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            repo = Path(tmp_dir)
            _init_git_repo(repo)
            (repo / "src").mkdir()
            (repo / "src" / "a.py").write_text("print('hi')\n", encoding="utf-8")
            _git(repo, "add", "src/a.py")
            _git(repo, "commit", "-m", "initial")

            (repo / "docs").mkdir()
            (repo / "docs" / "café notes").mkdir()
            _git(repo, "mv", "src/a.py", "docs/a.md")
            (repo / "docs" / "café notes" / "my file.md").write_text("# café\n", encoding="utf-8")
            _git(repo, "add", "docs/a.md", "docs/café notes/my file.md")
            _git(repo, "commit", "-m", "rename and non-ascii")

            result = _run_cli("--event", "pull_request", "--git-diff-base", "HEAD^1", cwd=repo)
            self.assertEqual(result.returncode, 0, result.stderr)
            out = json.loads(result.stdout)
            self.assertEqual(out["python"], "true", "rename from src/a.py must trigger python")
            self.assertEqual(out["docs_website"], "true")
            self.assertEqual(out["docs_contracts"], "true")

            # Verify pure non-ASCII docs diff does not fall back to python due to C-quoting.
            (repo / "docs" / "café notes" / "second file.md").write_text("# two\n", encoding="utf-8")
            _git(repo, "add", "docs/café notes/second file.md")
            _git(repo, "commit", "-m", "pure non-ascii doc")

            pure_doc = _run_cli("--event", "pull_request", "--git-diff-base", "HEAD^1", cwd=repo)
            self.assertEqual(pure_doc.returncode, 0, pure_doc.stderr)
            doc_out = json.loads(pure_doc.stdout)
            self.assertEqual(doc_out["docs_website"], "true")
            self.assertEqual(doc_out["docs_contracts"], "true")
            self.assertEqual(doc_out["python"], "false")

    def test_git_diff_failure_exits_nonzero_without_fallback(self):
        result = _run_cli("--event", "pull_request", "--git-diff-base", "no-such-revision-for-ci-changes")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertIn("git diff", result.stderr)


if __name__ == "__main__":
    unittest.main()

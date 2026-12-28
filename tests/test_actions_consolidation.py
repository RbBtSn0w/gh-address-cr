"""Contracts for the operator-facing Actions entry points."""

import os
import subprocess
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github/workflows"


class ActionsConsolidationTests(unittest.TestCase):
    def test_operational_workflows(self):
        self.assertEqual({p.name for p in WORKFLOWS.glob("*.yml")}, {
            "antigravity-marketplace.yml", "ci.yml", "feedback-triage.yml", "homebrew.yml", "release.yml", "plugin-marketplace.yml", "pr-commit-semantics.yml", "pr-preview.yml",
        })

    def test_target_guard_runs_for_base_edits_and_rejects_other_main_sources(self):
        content = (WORKFLOWS / "ci.yml").read_text()
        ci = yaml.safe_load(content)
        events = ci[True]
        self.assertEqual(events["pull_request"]["types"], ["opened", "synchronize", "reopened", "labeled"])
        self.assertEqual(events["pull_request_target"]["types"], ["edited"])
        validate_base = ci["jobs"]["validate-base"]
        self.assertIn("github.event_name == 'pull_request_target'", validate_base["if"])
        # The guard is a real executable step, rather than a duplicated policy.
        guard = validate_base["steps"][0]["run"]
        for base, head, same_repo, expected in (
            ("main", "develop", "true", 0),
            ("main", "feature", "false", 0),
            ("improve_pr_install_ux", "ci/phase1-ci-dedup", "true", 0),
            ("improve_pr_install_ux", "fork-feature", "false", 1),
            ("develop", "feature", "true", 1),
            ("marketplace", "feature", "true", 1),
            ("release/v3", "feature", "true", 1),
        ):
            with self.subTest(base=base, head=head, same_repo=same_repo):
                env = dict(os.environ, BASE_REF=base, HEAD_REF=head, SAME_REPO=same_repo)
                result = subprocess.run(["bash", "-c", guard], env=env,
                                        capture_output=True, text=True, timeout=5)
                self.assertEqual(result.returncode, expected, result.stderr)

    def test_publication_boundaries_remain_independently_retryable(self):
        release = (WORKFLOWS / "release.yml").read_text()
        brew = (WORKFLOWS / "homebrew.yml").read_text()
        self.assertTrue(release.startswith("name: Release\n"))
        self.assertTrue(brew.startswith("name: Homebrew\n"))
        self.assertIn("uses: ./.github/workflows/homebrew.yml", release)
        self.assertIn("workflow_dispatch:", brew)
        self.assertIn("needs: [publish-bottles, verify-bottles]", brew)
        for target in ("macos-15", "macos-26"):
            self.assertIn(target, brew)
        for removed in ("macos-15-intel", "macos-26-intel"):
            self.assertNotIn(removed, brew)

    def test_metadata_event_never_executes_source_or_produces_preview(self):
        ci = yaml.safe_load((WORKFLOWS / "ci.yml").read_text())
        validate_base = ci["jobs"]["validate-base"]
        self.assertEqual(validate_base["permissions"], {})
        for step in validate_base.get("steps", []):
            self.assertNotIn("uses", step)
        self.assertNotIn("secrets.", yaml.safe_dump(validate_base))
        source_jobs = [name for name in ci["jobs"] if name not in {"validate-base", "ci-gate"}]
        self.assertTrue(source_jobs)
        for job in source_jobs:
            with self.subTest(job=job):
                self.assertIn("github.event_name != 'pull_request_target'", ci["jobs"][job].get("if", ""))

        ci_gate = ci["jobs"]["ci-gate"]
        self.assertEqual(ci_gate["if"], "always()")
        self.assertEqual(ci_gate["permissions"], {})
        for step in ci_gate.get("steps", []):
            self.assertNotIn("uses", step)
        gate_dump = yaml.safe_dump(ci_gate)
        self.assertNotIn("secrets.", gate_dump)
        self.assertNotIn("actions/checkout", gate_dump)
        expected_needs = set(ci["jobs"]) - {"ci-gate"}
        self.assertEqual(set(ci_gate["needs"]), expected_needs)

        gate_script = ci_gate["steps"][0]["run"]
        base_env = {
            "EVENT_NAME": "pull_request",
            "VALIDATE_BASE_RESULT": "success",
            "CHANGES_RESULT": "success",
            "LINT_RESULT": "skipped",
            "DOCS_CONTRACTS_RESULT": "skipped",
            "TEST_RESULT": "skipped",
            "PACKAGE_AND_PLUGIN_RESULT": "skipped",
            "OTEL_MIN_RESULT": "skipped",
            "PLUGIN_MARKETPLACE_RESULT": "skipped",
            "RELEASE_CONTRACTS_RESULT": "skipped",
            "DOCS_CONTRACTS_NEEDED": "false",
            "PYTHON_NEEDED": "false",
            "OTEL_NEEDED": "false",
            "SKILL_PLUGIN_NEEDED": "false",
            "RELEASE_NEEDED": "false",
            "FULL_MATRIX": "false",
        }
        gate_cases = [
            ("pull_request_target_all_skipped", {
                **base_env,
                "EVENT_NAME": "pull_request_target",
                "CHANGES_RESULT": "skipped",
            }, 0),
            ("pull_request_target_rejects_source_execution", {
                **base_env,
                "EVENT_NAME": "pull_request_target",
                "CHANGES_RESULT": "success",
            }, 1),
            ("pull_request_website_only", base_env, 0),
            ("pull_request_docs_contracts", {
                **base_env,
                "DOCS_CONTRACTS_NEEDED": "true",
                "DOCS_CONTRACTS_RESULT": "success",
            }, 0),
            ("pull_request_fail_closed_missing_expected_lane", {
                **base_env,
                "PYTHON_NEEDED": "true",
                "LINT_RESULT": "success",
                "TEST_RESULT": "skipped",
                "PACKAGE_AND_PLUGIN_RESULT": "success",
            }, 1),
            ("pull_request_rejects_downstream_failure", {
                **base_env,
                "PYTHON_NEEDED": "true",
                "LINT_RESULT": "failure",
                "TEST_RESULT": "success",
                "PACKAGE_AND_PLUGIN_RESULT": "success",
            }, 1),
        ]
        for label, case_env, expected_rc in gate_cases:
            with self.subTest(gate_case=label):
                result = subprocess.run(
                    ["bash", "-eu", "-o", "pipefail", "-c", gate_script],
                    env={**os.environ, **case_env},
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                self.assertEqual(result.returncode, expected_rc, result.stderr + result.stdout)

        self.assertEqual(
            ci["concurrency"]["cancel-in-progress"],
            "${{ github.event_name == 'pull_request' && github.event.action != 'labeled' }}",
        )
        self.assertNotIn("pr-preview", ci["jobs"])
        preview = (WORKFLOWS / "pr-preview.yml").read_text()
        self.assertIn("  pull_request:", preview)
        for denied in ("  pull_request_target:", "  push:", "  schedule:", "  workflow_run:"):
            self.assertNotIn(denied, preview)
        for job in ("verify-ci", "pr-preview", "pr-preview-comment", "pr-preview-cleanup"):
            block = preview.split(f"  {job}:\n", 1)[1].split("    steps:\n", 1)[0]
            self.assertIn("if: github.event_name == 'pull_request'", block)
        verify_ci = preview.split("  verify-ci:\n", 1)[1].split("  pr-preview:\n", 1)[0]
        self.assertNotIn("actions/checkout", verify_ci)
        comment = preview.split("  pr-preview-comment:\n", 1)[1].split("  pr-preview-cleanup:\n", 1)[0]
        self.assertIn("head.repo.full_name == github.repository", comment)
        self.assertNotIn("actions/checkout", comment)
        preview_data = yaml.safe_load(preview)
        cleanup_job = preview_data["jobs"]["pr-preview-cleanup"]
        self.assertEqual(
            cleanup_job["if"],
            "github.event_name == 'pull_request' && github.event.action == 'closed' "
            "&& github.event.pull_request.base.ref == 'main' "
            "&& github.event.pull_request.head.repo.full_name == github.repository",
        )
        cleanup = preview.split("  pr-preview-cleanup:\n", 1)[1]
        self.assertNotIn("actions/checkout", cleanup)

"""CI execution receipts must prove the same event-bound merge was tested."""

import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.release import branch_validation as validation


class BranchValidationTests(unittest.TestCase):
    def setUp(self):
        self.expected = {
            "schema_version": "branch-validation.v1", "repository": "owner/repo",
            "pr_number": 42, "head_sha": "a" * 40, "base_sha": "b" * 40,
            "run_id": 12, "run_attempt": 2,
        }
        self.context = {**self.expected, "tested_merge_sha": "c" * 40,
                        "merge_parents": ["b" * 40, "a" * 40]}
        self.rows = [{**self.context, "source": source} for source in validation.SOURCES]

    def test_aggregate_matching_tested_contexts(self):
        self.assertEqual(validation.validate_sources(self.rows, self.expected), self.context)

    def test_reject_mixed_revision_stale_identity_and_malformed_receipts(self):
        changes = {
            "tested_merge_sha": "d" * 40, "base_sha": "d" * 40,
            "head_sha": "d" * 40, "schema_version": "branch-validation.v2",
            "merge_parents": ["a" * 40, "b" * 40], "run_attempt": 1,
            "run_id": 11, "repository": "other/repo", "pr_number": True,
        }
        for field, value in changes.items():
            with self.subTest(field=field):
                rows = copy.deepcopy(self.rows)
                rows[-1][field] = value
                with self.assertRaises(ValueError):
                    validation.validate_sources(rows, self.expected)

    def test_reject_missing_duplicate_unknown_source_and_extra_fields(self):
        for rows in (self.rows[:-1], self.rows + self.rows[:1],
                     [{**row, "source": "unknown"} for row in self.rows],
                     [{**row, "unexpected": "data"} for row in self.rows]):
            with self.assertRaises(ValueError):
                validation.validate_sources(rows, self.expected)

    def test_capture_records_git_checkout_not_event_merge_guess(self):
        result = unittest.mock.Mock(stdout="c" * 40 + " " + "b" * 40 + " " + "a" * 40 + "\n")
        with patch.object(validation.shared, "command", return_value=result):
            self.assertEqual(validation.capture(self.expected), self.context)
        result.stdout = "a" * 40 + " " + "b" * 40
        with patch.object(validation.shared, "command", return_value=result):
            with self.assertRaises(ValueError):
                validation.capture(self.expected)

    def test_event_is_ordinary_pr_only(self):
        event = {"repository": {"full_name": "owner/repo"}, "number": 42,
                 "pull_request": {"head": {"sha": "a" * 40}, "base": {"sha": "b" * 40}}}
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "event.json"
            path.write_text(json.dumps(event))
            env = {"GITHUB_EVENT_NAME": "pull_request", "GITHUB_EVENT_PATH": str(path),
                   "GITHUB_REPOSITORY": "owner/repo", "GITHUB_RUN_ID": "12", "GITHUB_RUN_ATTEMPT": "2"}
            with patch.dict(validation.os.environ, env, clear=True):
                self.assertEqual(validation.event_identity(), self.expected)
            env["GITHUB_EVENT_NAME"] = "pull_request_target"
            with patch.dict(validation.os.environ, env, clear=True):
                with self.assertRaises(ValueError):
                    validation.event_identity()

    def test_ci_retires_branch_validation_context_and_source_artifacts(self):
        import yaml

        text = (Path(__file__).resolve().parents[1] / ".github/workflows/ci.yml").read_text()
        self.assertNotIn("record-pr-validation-context:", text)
        self.assertNotIn("branch-validation-source-", text)
        self.assertNotIn("scripts.release.branch_validation", text)
        workflow = yaml.safe_load(text)
        self.assertNotIn("record-pr-validation-context", workflow["jobs"])
        for job_name, job in workflow["jobs"].items():
            for step in job.get("steps", []):
                with_cfg = step.get("with") or {}
                self.assertNotIn("branch-validation", str(with_cfg.get("name", "")), job_name)
                self.assertNotIn("branch-validation", str(with_cfg.get("path", "")), job_name)

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gh_address_cr.core import gate


class FinalGateTestCase(unittest.TestCase):
    def test_native_final_gate_writes_lifecycle_artifact_and_summary_reference(self):
        from gh_address_cr.commands.final_gate import write_native_final_gate_artifacts
        from gh_address_cr.core.gate import GateResult
        from gh_address_cr.core.session import SessionManager

        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"GH_ADDRESS_CR_STATE_DIR": tmp}, clear=False):
                manager = SessionManager("octo/example", "102")
                manager.save(manager.create(status="WAITING_FOR_GATE"))
                result = GateResult(
                    repo="octo/example",
                    pr_number="102",
                    counts={key: 0 for key in gate.COUNT_KEYS},
                    failure_codes=[],
                )

                summary_path, _ = write_native_final_gate_artifacts(
                    "octo/example", "102", "gate-test", result
                )

                lifecycle_path = manager.workspace_path / "cr-metrics.json"
                lifecycle = json.loads(lifecycle_path.read_text(encoding="utf-8"))
                summary = summary_path.read_text(encoding="utf-8")

        self.assertEqual(lifecycle["schema_version"], "cr-lifecycle.v1")
        self.assertIn(f"- cr_metrics_path: {lifecycle_path}", summary)
        self.assertIn("- cr_metrics_status: SUCCESS", summary)

    def test_lifecycle_projection_failure_is_visible_and_does_not_fail_artifact_write(self):
        from gh_address_cr.commands.final_gate import write_native_final_gate_artifacts
        from gh_address_cr.core.gate import GateResult
        from gh_address_cr.core.session import SessionManager

        with tempfile.TemporaryDirectory() as tmp:
            with (
                patch.dict(os.environ, {"GH_ADDRESS_CR_STATE_DIR": tmp}, clear=False),
                patch(
                    "gh_address_cr.core.cr_metrics.build_cr_summary",
                    side_effect=OSError("injected metrics failure"),
                ),
            ):
                manager = SessionManager("octo/example", "102")
                manager.save(manager.create(status="WAITING_FOR_GATE"))
                result = GateResult(
                    repo="octo/example",
                    pr_number="102",
                    counts={key: 0 for key in gate.COUNT_KEYS},
                    failure_codes=[],
                )

                summary_path, telemetry = write_native_final_gate_artifacts(
                    "octo/example", "102", "gate-test", result
                )

                summary = summary_path.read_text(encoding="utf-8")
                lifecycle = json.loads((manager.workspace_path / "cr-metrics.json").read_text(encoding="utf-8"))

        self.assertIsNotNone(telemetry)
        self.assertIn("- cr_metrics_status: UNAVAILABLE", summary)
        self.assertIn("cr-metrics projection unavailable: OSError", summary)
        self.assertEqual(lifecycle["schema_version"], "cr-lifecycle.v1")
        self.assertEqual(lifecycle["status"], "UNAVAILABLE")
        self.assertEqual(lifecycle["reason_code"], "CR_SUMMARY_UNAVAILABLE")

    def test_lifecycle_projection_failure_preserves_passing_final_gate_exit_code(self):
        from gh_address_cr.commands.final_gate import handle_final_gate
        from gh_address_cr.core.gate import GateResult
        from gh_address_cr.core.session import SessionManager

        result = GateResult(
            repo="octo/example",
            pr_number="102",
            counts={key: 0 for key in gate.COUNT_KEYS},
            failure_codes=[],
        )
        with tempfile.TemporaryDirectory() as tmp:
            with (
                patch.dict(
                    os.environ,
                    {"GH_ADDRESS_CR_STATE_DIR": tmp, "DISABLE_TELEMETRY": "1"},
                    clear=False,
                ),
                patch("gh_address_cr.commands.final_gate.core_gate.Gatekeeper.run", return_value=result),
                patch(
                    "gh_address_cr.core.cr_metrics.build_cr_summary",
                    side_effect=OSError("injected metrics failure"),
                ),
                contextlib.redirect_stdout(stdout := io.StringIO()),
            ):
                manager = SessionManager("octo/example", "102")
                manager.save(manager.create(status="WAITING_FOR_GATE"))
                exit_code = handle_final_gate(
                    "octo/example",
                    "102",
                    ["--machine", "--no-auto-clean"],
                )
                lifecycle = json.loads((manager.workspace_path / "cr-metrics.json").read_text(encoding="utf-8"))

        payload = json.loads(stdout.getvalue())
        self.assertEqual(exit_code, 0)
        self.assertEqual(payload["status"], "PASSED")
        self.assertEqual(payload["completion_summary"]["lifecycle_status"], "UNAVAILABLE")
        self.assertEqual(payload["completion_summary"]["lifecycle_completeness"], "unavailable")
        self.assertEqual(payload["completion_summary"]["lifecycle_diagnostic_count"], "1")
        self.assertEqual(lifecycle["status"], "UNAVAILABLE")
        self.assertIn("cr-metrics projection unavailable: OSError", lifecycle["diagnostics"])

    def test_local_stale_revision_recovery_records_item_evidence(self):
        result = gate.GateResult(
            repo="octo/example",
            pr_number="102",
            counts={},
            failure_codes=["FINAL_GATE_STALE_REVISION_EVIDENCE"],
            logic_validation_signals=[
                {
                    "item_id": "local:stale-finding",
                    "item_kind": "local_finding",
                    "signal_type": "stale_revision_evidence",
                    "gate_effect": "blocking",
                }
            ],
        )

        summary = result.to_machine_summary()

        self.assertIn("agent evidence add octo/example 102 --item-id local:stale-finding", summary["next_action"])
        self.assertNotIn("gh-address-cr findings", summary["next_action"])

    def test_local_missing_validation_recovery_records_item_evidence(self):
        result = gate.GateResult(
            repo="octo/example",
            pr_number="102",
            counts={},
            failure_codes=["FINAL_GATE_MISSING_VALIDATION_EVIDENCE"],
            logic_validation_signals=[
                {
                    "item_id": "local:missing-validation",
                    "item_kind": "local_finding",
                    "signal_type": "missing_required_evidence",
                    "gate_effect": "blocking",
                }
            ],
        )

        summary = result.to_machine_summary()

        self.assertIn(
            "agent evidence add octo/example 102 --item-id local:missing-validation",
            summary["next_action"],
        )
        self.assertNotIn("gh-address-cr findings", summary["next_action"])

    def test_stale_revision_failure_returns_targeted_validation_recovery(self):
        result = gate.GateResult(
            repo="octo/example",
            pr_number="102",
            counts={},
            failure_codes=["FINAL_GATE_STALE_REVISION_EVIDENCE"],
            logic_validation_signals=[
                {
                    "item_id": "github-thread:THREAD_STALE",
                    "signal_type": "stale_revision_evidence",
                    "gate_effect": "blocking",
                }
            ],
        )

        summary = result.to_machine_summary()

        self.assertEqual(summary["waiting_on"], "validation_evidence")
        self.assertIn(
            "gh-address-cr agent evidence add octo/example 102 --item-id github-thread:THREAD_STALE",
            summary["next_action"],
        )

    def test_stack_gate_missing_snapshot_preserves_input_error_semantics(self):
        from gh_address_cr.commands.final_gate import handle_final_gate

        stdout = io.StringIO()
        with (
            patch(
                "gh_address_cr.commands.final_gate.core_stack_gate.run_stack_gate",
                side_effect=FileNotFoundError("Snapshot file not found: missing.json"),
            ),
            contextlib.redirect_stdout(stdout),
        ):
            exit_code = handle_final_gate(
                "octo/example",
                "102",
                ["--stack", "--machine", "--snapshot", "missing.json", "--no-auto-clean"],
            )

        payload = json.loads(stdout.getvalue())
        self.assertEqual(exit_code, 2)
        self.assertEqual(payload["reason_code"], "FINAL_GATE_INPUT_MISSING")

    def test_stack_member_runtime_failure_uses_evaluation_error_semantics(self):
        from gh_address_cr.commands.final_gate import handle_final_gate

        stdout = io.StringIO()
        with (
            patch(
                "gh_address_cr.commands.final_gate.core_stack_gate.run_stack_gate",
                side_effect=RuntimeError("GitHub member facts unavailable"),
            ),
            contextlib.redirect_stdout(stdout),
        ):
            exit_code = handle_final_gate(
                "octo/example",
                "102",
                ["--stack", "--machine", "--no-auto-clean"],
            )

        payload = json.loads(stdout.getvalue())
        self.assertEqual(exit_code, 5)
        self.assertEqual(payload["reason_code"], "FINAL_GATE_EVALUATION_FAILED")

    def test_stack_discovery_failure_reports_stack_context_recovery_scope(self):
        from gh_address_cr.commands.final_gate import handle_final_gate
        from gh_address_cr.core.stack_gate import StackContextDiscoveryError

        stdout = io.StringIO()
        with (
            patch(
                "gh_address_cr.commands.final_gate.core_stack_gate.run_stack_gate",
                side_effect=StackContextDiscoveryError("Opening stack context could not be read."),
            ),
            contextlib.redirect_stdout(stdout),
        ):
            exit_code = handle_final_gate(
                "octo/example",
                "102",
                ["--stack", "--machine", "--no-auto-clean"],
            )

        payload = json.loads(stdout.getvalue())
        self.assertEqual(exit_code, 5)
        self.assertEqual(payload["reason_code"], "STACK_CONTEXT_UNAVAILABLE")
        self.assertEqual(payload["waiting_on"], "stack_context")
        self.assertEqual(payload["completion_scope"], "stack_segment")
        self.assertEqual(payload["stack_merge_readiness"], "unknown")

    def test_stack_discovery_failure_with_auth_cause_reports_github_auth_waiting_on(self):
        from gh_address_cr.commands.final_gate import handle_final_gate
        from gh_address_cr.core.stack_gate import StackContextDiscoveryError
        from gh_address_cr.github.errors import GitHubAuthError

        auth_exc = GitHubAuthError("Missing authentication.")
        discovery_exc = StackContextDiscoveryError("Opening stack context could not be read.")
        discovery_exc.__cause__ = auth_exc

        stdout = io.StringIO()
        with (
            patch(
                "gh_address_cr.commands.final_gate.core_stack_gate.run_stack_gate",
                side_effect=discovery_exc,
            ),
            contextlib.redirect_stdout(stdout),
        ):
            exit_code = handle_final_gate(
                "octo/example",
                "102",
                ["--stack", "--machine", "--no-auto-clean"],
            )

        payload = json.loads(stdout.getvalue())
        self.assertEqual(exit_code, 5)
        self.assertEqual(payload["reason_code"], "STACK_CONTEXT_UNAVAILABLE")
        self.assertEqual(payload["waiting_on"], "github_auth")
        self.assertIn("gh auth login", payload["next_action"])

    def test_passing_stack_gate_honors_auto_clean_and_no_auto_clean(self):
        from gh_address_cr.commands.final_gate import handle_final_gate
        from gh_address_cr.core.runtime_kernel.stack import project_stack_context
        from gh_address_cr.core.session import SessionManager
        from gh_address_cr.core.stack_gate import StackGateResult
        from tests.helpers import stack_observation

        context = project_stack_context(stack_observation(selected_pr_number="102"))
        result = StackGateResult(
            repo="octo/example",
            selected_pr_number="102",
            stack_context=context,
            covered_pr_numbers=("101", "102"),
            member_outcomes=(),
            check_requirement="required",
        )
        for auto_clean in (True, False):
            with self.subTest(auto_clean=auto_clean), tempfile.TemporaryDirectory() as tmp:
                with (
                    patch.dict(
                        os.environ,
                        {"GH_ADDRESS_CR_STATE_DIR": tmp, "DISABLE_TELEMETRY": "1"},
                        clear=False,
                    ),
                    patch(
                        "gh_address_cr.commands.final_gate.core_stack_gate.run_stack_gate",
                        return_value=result,
                    ),
                    contextlib.redirect_stdout(stdout := io.StringIO()),
                ):
                    manager = SessionManager("octo/example", "102")
                    manager.save(manager.create(status="WAITING_FOR_GATE"))
                    workspace = manager.workspace_path
                    exit_code = handle_final_gate(
                        "octo/example",
                        "102",
                        ["--stack", "--machine", "--auto-clean" if auto_clean else "--no-auto-clean"],
                    )

                    self.assertEqual(exit_code, 0)
                    self.assertEqual(workspace.exists(), not auto_clean)
                    payload = json.loads(stdout.getvalue())
                    self.assertEqual(payload["check_requirement"], "required")
                    self.assertEqual(payload["stack_gate"]["check_requirement"], "required")
                    self.assertEqual(payload["completion_summary"]["line"], payload["completion_summary_line"])
                    self.assertIn("scope: stack segment through PR #102", payload["completion_summary_line"])
                    self.assertIn("**gh-address-cr stack: PASSED**", payload["completion_summary"]["markdown"])
                    self.assertIn("stack segment through PR #102", payload["completion_summary"]["markdown"])
                    self.assertIn("threads: 0", payload["completion_summary_line"])
                    self.assertIn("reviews: 0", payload["completion_summary_line"])
                    self.assertIn("duration:", payload["completion_summary_line"])
                    self.assertIn("slowest:", payload["completion_summary_line"])
                    self.assertIn("issues:", payload["completion_summary_line"])
                    self.assertIn("sources", payload["telemetry"])
                    self.assertIn("total_observed_duration_ms", payload["telemetry"])
                    self.assertIn("inefficiency_flags", payload["telemetry"])
                    self.assertIn("Audit Summary:", payload["completion_summary_guidance"])
                    self.assertIn("sha256:", payload["completion_summary_guidance"])
                    artifact = Path(payload["artifact_path"])
                    self.assertTrue(artifact.is_file())
                    persisted = json.loads((artifact.parent / "stack-gate-result.json").read_text(encoding="utf-8"))
                    self.assertEqual(persisted["check_requirement"], "required")
                    if auto_clean:
                        archived = list((Path(tmp) / "archive" / "octo__example" / "pr-102").glob("*"))
                        self.assertEqual(len(archived), 1)
                        self.assertTrue((archived[0] / "stack-audit-summary.md").is_file())
                        self.assertTrue((archived[0] / "cr-metrics.json").is_file())

    def test_stack_audit_summary_omits_public_member_list(self):
        from gh_address_cr.commands.final_gate import write_stack_final_gate_artifacts
        from gh_address_cr.core.runtime_kernel.stack import project_stack_context
        from gh_address_cr.core.stack_gate import StackGateResult
        from tests.helpers import stack_observation

        context = project_stack_context(stack_observation(selected_pr_number="102"))
        result = StackGateResult(
            repo="octo/example",
            selected_pr_number="102",
            stack_context=context,
            covered_pr_numbers=("101", "102"),
            member_outcomes=(),
        )
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(
                os.environ,
                {"GH_ADDRESS_CR_STATE_DIR": tmp, "DISABLE_TELEMETRY": "1"},
                clear=False,
            ):
                artifact, _ = write_stack_final_gate_artifacts(
                    "octo/example",
                    "102",
                    "privacy-test",
                    result,
                )

                text = artifact.read_text(encoding="utf-8")

        self.assertIn("covered_member_count: 2", text)
        self.assertNotIn("covered_pr_numbers", text)
        self.assertNotIn("101, 102", text)
        self.assertNotIn("topology_fingerprint", text)
        self.assertNotIn(tmp, text)
        self.assertNotIn("efficiency_report_path", text)

    def test_human_stack_gate_emits_full_completion_evidence(self):
        from gh_address_cr.commands.final_gate import handle_final_gate
        from gh_address_cr.core.runtime_kernel.stack import project_stack_context
        from gh_address_cr.core.stack_gate import StackGateResult
        from tests.helpers import stack_observation

        context = project_stack_context(stack_observation(selected_pr_number="102"))
        result = StackGateResult(
            repo="octo/example",
            selected_pr_number="102",
            stack_context=context,
            covered_pr_numbers=("101", "102"),
            member_outcomes=(),
        )
        with tempfile.TemporaryDirectory() as tmp:
            with (
                patch.dict(
                    os.environ,
                    {"GH_ADDRESS_CR_STATE_DIR": tmp, "DISABLE_TELEMETRY": "1"},
                    clear=False,
                ),
                patch(
                    "gh_address_cr.commands.final_gate.core_stack_gate.run_stack_gate",
                    return_value=result,
                ),
                contextlib.redirect_stdout(stdout := io.StringIO()),
            ):
                exit_code = handle_final_gate(
                    "octo/example",
                    "102",
                    ["--stack", "--no-auto-clean"],
                )

        output = stdout.getvalue()
        self.assertEqual(exit_code, 0)
        self.assertIn("Verified: 0 Unresolved Threads found", output)
        self.assertIn("Verified: 0 Pending Reviews found", output)
        self.assertIn("Session blocking items: 0", output)
        self.assertIn("Efficiency report path:", output)
        self.assertIn("Audit summary sha256:", output)
        self.assertIn("PR Completion Summary Guidance", output)

    def test_human_stack_gate_failure_keeps_diagnostics_artifacts_and_recovery(self):
        from gh_address_cr.commands.final_gate import handle_final_gate
        from gh_address_cr.core import protocol_codes
        from gh_address_cr.core.runtime_kernel.stack import project_stack_context
        from gh_address_cr.core.stack_gate import StackGateResult
        from tests.helpers import stack_observation

        context = project_stack_context(stack_observation(selected_pr_number="102"))
        result = StackGateResult(
            repo="octo/example",
            selected_pr_number="102",
            stack_context=context,
            covered_pr_numbers=("101", "102"),
            member_outcomes=(
                {
                    "pr_number": "101",
                    "status": "FAILED",
                    "reason_code": protocol_codes.STACK_MEMBER_SESSION_MISSING,
                    "counts": {"blocking_items_count": 1},
                },
            ),
            reason_code=protocol_codes.STACK_MEMBER_SESSION_MISSING,
            first_blocked_pr_number="101",
        )
        with tempfile.TemporaryDirectory() as tmp:
            with (
                patch.dict(
                    os.environ,
                    {"GH_ADDRESS_CR_STATE_DIR": tmp, "DISABLE_TELEMETRY": "1"},
                    clear=False,
                ),
                patch(
                    "gh_address_cr.commands.final_gate.core_stack_gate.run_stack_gate",
                    return_value=result,
                ),
                contextlib.redirect_stdout(stdout := io.StringIO()),
                contextlib.redirect_stderr(stderr := io.StringIO()),
            ):
                exit_code = handle_final_gate(
                    "octo/example",
                    "102",
                    ["--stack", "--no-auto-clean"],
                )

        output = stdout.getvalue()
        self.assertEqual(exit_code, 5)
        self.assertIn("Stack segment BLOCKED: #101, #102", output)
        self.assertIn("blocking_items_count=1", output)
        self.assertIn("reason_code=STACK_MEMBER_SESSION_MISSING", output)
        self.assertIn("Efficiency report path:", output)
        self.assertIn("Audit summary sha256:", output)
        self.assertIn("Next action: gh-address-cr review --auto-simple octo/example 101 --lean", output)
        self.assertIn("Do not send completion summary", output)
        self.assertIn("Stack gate FAILED", stderr.getvalue())

    def test_human_stale_stack_gate_suppresses_completion_summary(self):
        from gh_address_cr.commands.final_gate import handle_final_gate
        from gh_address_cr.core import protocol_codes
        from gh_address_cr.core.runtime_kernel.stack import project_stack_context
        from gh_address_cr.core.stack_gate import StackGateResult
        from tests.helpers import stack_observation

        context = project_stack_context(stack_observation(selected_pr_number="102"))
        result = StackGateResult(
            repo="octo/example",
            selected_pr_number="102",
            stack_context=context,
            covered_pr_numbers=("101", "102"),
            member_outcomes=(),
            reason_code=protocol_codes.STACK_CONTEXT_STALE,
        )
        with tempfile.TemporaryDirectory() as tmp:
            with (
                patch.dict(
                    os.environ,
                    {"GH_ADDRESS_CR_STATE_DIR": tmp, "DISABLE_TELEMETRY": "1"},
                    clear=False,
                ),
                patch(
                    "gh_address_cr.commands.final_gate.core_stack_gate.run_stack_gate",
                    return_value=result,
                ),
                contextlib.redirect_stdout(stdout := io.StringIO()),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                exit_code = handle_final_gate(
                    "octo/example",
                    "102",
                    ["--stack", "--no-auto-clean"],
                )

        output = stdout.getvalue()
        self.assertEqual(exit_code, 5)
        self.assertIn("Stack context changed during evaluation", output)
        self.assertNotIn("PR Completion Summary Guidance", output)
        self.assertNotIn("[gh-address-cr stack:", output)

    def test_parser_accepts_explicit_stack_scope_with_existing_check_policy(self):
        from gh_address_cr.commands.final_gate import _parse_final_gate_args

        parsed, error = _parse_final_gate_args(
            "octo/example",
            "77",
            ["--stack", "--machine", "--require-checks"],
        )

        self.assertIsNone(error)
        self.assertTrue(parsed.stack)
        self.assertTrue(parsed.require_checks)

    def evaluate(
        self,
        session,
        *,
        remote_threads=None,
        pending_reviews=None,
        current_login="agent-login",
        check_runs=None,
        check_requirement=None,
    ):
        return gate.evaluate_final_gate(
            session,
            remote_threads=remote_threads or [],
            pending_reviews=pending_reviews or [],
            current_login=current_login,
            check_runs=check_runs or [],
            check_requirement=check_requirement,
        )

    def passing_session(self):
        return {
            "repo": "octo/example",
            "pr_number": "77",
            "items": {
                "github-thread:THREAD_DONE": {
                    "item_id": "github-thread:THREAD_DONE",
                    "item_kind": "github_thread",
                    "thread_id": "THREAD_DONE",
                    "state": "closed",
                    "reply_evidence": {
                        "reply_url": "https://example.test/reply",
                        "author_login": "agent-login",
                    },
                    "validation_evidence": [{"command": "python3 -m unittest tests.test_final_gate", "exit_code": 0}],
                },
                "local-finding:FIXED": {
                    "item_id": "local-finding:FIXED",
                    "item_kind": "local_finding",
                    "state": "fixed",
                    "blocking": False,
                    "validation_evidence": [{"command": "python3 -m unittest tests.test_final_gate", "exit_code": 0}],
                },
            },
        }

    def test_gatekeeper_uses_canonical_session_and_current_github_facts(self):
        from gh_address_cr.core.session import SessionManager

        class GitHubFacts:
            @staticmethod
            def viewer_login():
                return "agent-login"

            @staticmethod
            def list_threads(_repo, _pr_number):
                return [
                    {"id": "THREAD_DONE", "isResolved": True},
                    {"id": "THREAD_OPEN", "isResolved": False},
                ]

            @staticmethod
            def list_pending_reviews(_repo, _pr_number, _current_login):
                return []

        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(
                os.environ,
                {"GH_ADDRESS_CR_STATE_DIR": tmp, "DISABLE_TELEMETRY": "1"},
                clear=False,
            ):
                manager = SessionManager("octo/example", "77")
                canonical = manager.create()
                canonical["items"] = self.passing_session()["items"]
                manager.save(canonical)

                stale_projection = json.loads(manager.session_path.read_text(encoding="utf-8"))
                stale_projection["items"]["local-finding:STALE"] = {
                    "item_id": "local-finding:STALE",
                    "item_kind": "local_finding",
                    "state": "open",
                    "blocking": True,
                }
                manager.session_path.write_text(json.dumps(stale_projection), encoding="utf-8")

                result = gate.Gatekeeper(github_client=GitHubFacts()).run(
                    "octo/example",
                    "77",
                    require_existing_session=True,
                )

                self.assertEqual(result.reason_code, "FINAL_GATE_UNRESOLVED_REMOTE_THREADS")
                self.assertEqual(result.counts["unresolved_remote_threads_count"], 1)
                self.assertEqual(result.counts["blocking_local_items_count"], 0)
                repaired = json.loads(manager.session_path.read_text(encoding="utf-8"))
                self.assertNotIn("local-finding:STALE", repaired["items"])

    def test_machine_summary_fields_are_stable_on_success(self):
        result = self.evaluate(
            self.passing_session(),
            remote_threads=[{"id": "THREAD_DONE", "isResolved": True}],
        )

        self.assertTrue(result.passed)
        self.assertEqual(result.exit_code, 0)
        self.assertEqual(result.failure_codes, [])

        summary = result.to_machine_summary()
        self.assertEqual(summary["status"], "PASSED")
        self.assertEqual(summary["repo"], "octo/example")
        self.assertEqual(summary["pr_number"], "77")
        self.assertIsNone(summary["reason_code"])
        self.assertIsNone(summary["waiting_on"])
        self.assertEqual(summary["exit_code"], 0)
        self.assertEqual(summary["next_action"], "Completion may be claimed.")
        self.assertEqual(summary["gate_scope"], "final")  # #119: authoritative scope
        self.assertEqual(summary["failure_codes"], [])
        self.assertIsNone(summary["check_requirement"])
        self.assertEqual(
            summary["counts"],
            {
                "unresolved_github_threads_count": 0,
                "pending_review_count": 0,
                "blocking_items_count": 0,
                "blocking_github_items_count": 0,
                "github_threads_missing_reply_count": 0,
                "missing_validation_evidence_count": 0,
                "blocking_local_items_count": 0,
                "pending_current_login_review_count": 0,
                "unresolved_remote_threads_count": 0,
                "pr_checks_count": 0,
                "pr_checks_failed_count": 0,
                "pr_checks_pending_count": 0,
                "pr_checks_not_green_count": 0,
                "logic_validation_blocking_count": 0,
                "logic_validation_advisory_count": 0,
                "pr_checks_missing_count": 0,
            },
        )

    def test_unresolved_remote_threads_fail_with_explicit_code(self):
        result = self.evaluate(
            self.passing_session(),
            remote_threads=[{"id": "THREAD_OPEN", "isResolved": False}],
        )

        self.assertFalse(result.passed)
        self.assertEqual(result.exit_code, 5)
        self.assertEqual(result.reason_code, "FINAL_GATE_UNRESOLVED_REMOTE_THREADS")
        self.assertEqual(result.failure_codes, ["FINAL_GATE_UNRESOLVED_REMOTE_THREADS"])
        self.assertEqual(result.counts["unresolved_remote_threads_count"], 1)
        summary = result.to_machine_summary()
        self.assertEqual(summary["waiting_on"], "remote_threads")
        self.assertIn("gh-address-cr address octo/example 77 --lean", summary["next_action"])
        self.assertEqual(summary["commands"]["final_gate"], "gh-address-cr final-gate octo/example 77")

    def test_unknown_next_action_fails_closed(self):
        self.assertEqual(gate._next_action(None), "Status unknown: pending check results.")

    def test_resolved_thread_without_reply_evidence_still_fails(self):
        session = self.passing_session()
        session["items"]["github-thread:THREAD_DONE"].pop("reply_evidence")

        result = self.evaluate(
            session,
            remote_threads=[{"id": "THREAD_DONE", "isResolved": True}],
        )

        self.assertFalse(result.passed)
        self.assertEqual(result.reason_code, "FINAL_GATE_MISSING_REPLY_EVIDENCE")
        self.assertEqual(result.failure_codes, ["FINAL_GATE_MISSING_REPLY_EVIDENCE"])
        self.assertEqual(result.counts["github_threads_missing_reply_count"], 1)
        summary = result.to_machine_summary()
        self.assertEqual(summary["waiting_on"], "reply_evidence")
        self.assertIn("gh-address-cr agent evidence add octo/example 77", summary["next_action"])
        self.assertIn("--reply-url", summary["next_action"])
        self.assertEqual(summary["reply_evidence_blockers"][0]["recoverability"], "reconcile")

    def test_historical_closed_thread_without_reply_evidence_is_non_blocking(self):
        result = self.evaluate(
            {
                "repo": "octo/example",
                "pr_number": "77",
                "items": {
                    "github-thread:THREAD_HISTORY": {
                        "item_id": "github-thread:THREAD_HISTORY",
                        "item_kind": "github_thread",
                        "thread_id": "THREAD_HISTORY",
                        "state": "closed",
                        "status": "CLOSED",
                        "historical_remote_only": True,
                        "blocking": False,
                    }
                },
            },
            remote_threads=[{"id": "THREAD_HISTORY", "isResolved": True}],
        )

        self.assertTrue(result.passed, result.to_machine_summary())
        self.assertEqual(result.counts["github_threads_missing_reply_count"], 0)
        summary = result.to_machine_summary()
        self.assertEqual(summary["historical_reply_items"][0]["reason_code"], "CLOSED_HISTORICAL_ITEM")
        self.assertEqual(summary["historical_reply_items"][0]["recoverability"], "non_blocking")

    def test_historical_closed_thread_without_remote_fact_still_blocks(self):
        result = self.evaluate(
            {
                "repo": "octo/example",
                "pr_number": "77",
                "items": {
                    "github-thread:THREAD_HISTORY": {
                        "item_id": "github-thread:THREAD_HISTORY",
                        "item_kind": "github_thread",
                        "thread_id": "THREAD_HISTORY",
                        "state": "closed",
                        "status": "CLOSED",
                        "historical_remote_only": True,
                        "blocking": False,
                    }
                },
            },
            remote_threads=[],
        )

        self.assertFalse(result.passed)
        self.assertEqual(result.reason_code, "FINAL_GATE_MISSING_REPLY_EVIDENCE")
        summary = result.to_machine_summary()
        self.assertEqual(summary["reply_evidence_blockers"][0]["recoverability"], "reconcile")
        self.assertEqual(summary["historical_reply_items"], [])

    def test_historical_non_terminal_thread_with_resolved_remote_still_blocks(self):
        result = self.evaluate(
            {
                "repo": "octo/example",
                "pr_number": "77",
                "items": {
                    "github-thread:THREAD_HISTORY": {
                        "item_id": "github-thread:THREAD_HISTORY",
                        "item_kind": "github_thread",
                        "thread_id": "THREAD_HISTORY",
                        "state": "open",
                        "status": "OPEN",
                        "historical_remote_only": True,
                        "blocking": True,
                    }
                },
            },
            remote_threads=[{"id": "THREAD_HISTORY", "isResolved": True}],
        )

        self.assertFalse(result.passed)
        self.assertEqual(result.reason_code, "FINAL_GATE_MISSING_REPLY_EVIDENCE")
        summary = result.to_machine_summary()
        self.assertEqual(summary["reply_evidence_blockers"][0]["recoverability"], "reconcile")
        self.assertEqual(summary["historical_reply_items"], [])

    def test_pending_review_from_current_login_fails(self):
        result = self.evaluate(
            self.passing_session(),
            remote_threads=[{"id": "THREAD_DONE", "isResolved": True}],
            pending_reviews=[
                {"id": "review-other", "state": "PENDING", "user": {"login": "other"}},
                {"id": "review-agent", "state": "PENDING", "user": {"login": "agent-login"}},
            ],
        )

        self.assertFalse(result.passed)
        self.assertEqual(result.reason_code, "FINAL_GATE_PENDING_CURRENT_LOGIN_REVIEW")
        self.assertEqual(result.failure_codes, ["FINAL_GATE_PENDING_CURRENT_LOGIN_REVIEW"])
        self.assertEqual(result.counts["pending_current_login_review_count"], 1)
        self.assertEqual(result.to_machine_summary()["waiting_on"], "pending_review")

    def test_blocking_local_items_fail(self):
        session = self.passing_session()
        session["items"]["local-finding:OPEN"] = {
            "item_id": "local-finding:OPEN",
            "item_kind": "local_finding",
            "state": "open",
            "blocking": True,
        }

        result = self.evaluate(
            session,
            remote_threads=[{"id": "THREAD_DONE", "isResolved": True}],
        )

        self.assertFalse(result.passed)
        self.assertEqual(result.reason_code, "FINAL_GATE_BLOCKING_LOCAL_ITEMS")
        self.assertEqual(result.failure_codes, ["FINAL_GATE_BLOCKING_LOCAL_ITEMS"])
        self.assertEqual(result.counts["blocking_local_items_count"], 1)
        self.assertEqual(result.counts["blocking_items_count"], 1)
        self.assertEqual(result.to_machine_summary()["waiting_on"], "local_items")

    def test_blocking_github_items_fail(self):
        session = self.passing_session()
        session["items"]["github-thread:THREAD_BLOCKED"] = {
            "item_id": "github-thread:THREAD_BLOCKED",
            "item_kind": "github_thread",
            "thread_id": "THREAD_BLOCKED",
            "state": "publish_ready",
            "blocking": True,
        }

        result = self.evaluate(
            session,
            remote_threads=[{"id": "THREAD_DONE", "isResolved": True}],
        )

        self.assertFalse(result.passed)
        self.assertEqual(result.reason_code, "FINAL_GATE_BLOCKING_GITHUB_ITEMS")
        self.assertEqual(result.failure_codes, ["FINAL_GATE_BLOCKING_GITHUB_ITEMS"])
        self.assertEqual(result.counts["blocking_github_items_count"], 1)
        self.assertEqual(result.counts["blocking_items_count"], 1)
        self.assertEqual(result.to_machine_summary()["waiting_on"], "github_items")

    def test_terminal_local_finding_without_validation_evidence_fails(self):
        session = self.passing_session()
        session["items"]["local-finding:FIXED"].pop("validation_evidence")

        result = self.evaluate(
            session,
            remote_threads=[{"id": "THREAD_DONE", "isResolved": True}],
        )

        self.assertFalse(result.passed)
        self.assertEqual(result.reason_code, "FINAL_GATE_MISSING_VALIDATION_EVIDENCE")
        self.assertEqual(
            result.failure_codes,
            ["FINAL_GATE_MISSING_VALIDATION_EVIDENCE", "FINAL_GATE_LOGIC_VALIDATION_BLOCKING"],
        )
        self.assertEqual(result.counts["missing_validation_evidence_count"], 1)
        self.assertEqual(result.to_machine_summary()["waiting_on"], "validation_evidence")

    def test_terminal_local_finding_with_failing_validation_fails(self):
        # #117: failing validation logs must not satisfy the gate.
        session = self.passing_session()
        session["items"]["local-finding:FIXED"]["validation_evidence"] = [
            {"command": "python3 -m unittest", "result": "failed"}
        ]

        result = self.evaluate(
            session,
            remote_threads=[{"id": "THREAD_DONE", "isResolved": True}],
        )

        self.assertFalse(result.passed)
        self.assertEqual(result.reason_code, "FINAL_GATE_MISSING_VALIDATION_EVIDENCE")
        self.assertEqual(result.counts["missing_validation_evidence_count"], 1)

    def test_logic_validation_blocking_signal_fails_final_gate(self):
        session = self.passing_session()
        session["items"]["github-thread:THREAD_DONE"]["completion_claim"] = "ready_to_publish"
        session["items"]["github-thread:THREAD_DONE"]["state"] = "open"

        result = self.evaluate(session, remote_threads=[{"id": "THREAD_DONE", "isResolved": True}])

        self.assertFalse(result.passed)
        self.assertIn("FINAL_GATE_LOGIC_VALIDATION_BLOCKING", result.failure_codes)
        self.assertEqual(result.counts["logic_validation_blocking_count"], 1)
        summary = result.to_machine_summary()
        self.assertEqual(summary["logic_validation_signals"][0]["signal_type"], "state_contradiction")

    def test_missing_required_evidence_counts_as_blocking_logic_validation(self):
        session = self.passing_session()
        session["items"]["local-finding:FIXED"].pop("validation_evidence")

        result = self.evaluate(session, remote_threads=[{"id": "THREAD_DONE", "isResolved": True}])

        blocking_signals = [
            signal
            for signal in result.to_machine_summary()["logic_validation_signals"]
            if signal["gate_effect"] == "blocking"
        ]
        self.assertEqual(len(blocking_signals), 1)
        self.assertEqual(blocking_signals[0]["signal_type"], "missing_required_evidence")
        self.assertEqual(result.counts["logic_validation_blocking_count"], len(blocking_signals))

    def test_logic_validation_advisory_signal_does_not_block_final_gate(self):
        session = self.passing_session()
        session["items"]["github-thread:THREAD_DONE"]["logic_confidence"] = "low"

        result = self.evaluate(session, remote_threads=[{"id": "THREAD_DONE", "isResolved": True}])

        self.assertTrue(result.passed)
        self.assertEqual(result.counts["logic_validation_advisory_count"], 1)
        self.assertEqual(result.to_machine_summary()["logic_validation_signals"][0]["gate_effect"], "advisory")

    def test_failed_and_pending_checks_fail_when_required(self):
        result = self.evaluate(
            self.passing_session(),
            remote_threads=[{"id": "THREAD_DONE", "isResolved": True}],
            check_runs=[
                {"name": "unit", "state": "failure"},
                {"name": "lint", "state": "queued"},
                {"name": "docs", "state": "success"},
            ],
            check_requirement="all",
        )

        self.assertFalse(result.passed)
        self.assertEqual(result.reason_code, "FINAL_GATE_PR_CHECKS_NOT_GREEN")
        self.assertEqual(result.failure_codes, ["FINAL_GATE_PR_CHECKS_NOT_GREEN"])
        self.assertEqual(result.counts["pr_checks_count"], 3)
        self.assertEqual(result.counts["pr_checks_failed_count"], 1)
        self.assertEqual(result.counts["pr_checks_pending_count"], 1)
        self.assertEqual(result.counts["pr_checks_not_green_count"], 2)
        self.assertEqual(result.check_requirement, "all")
        self.assertEqual(result.to_machine_summary()["waiting_on"], "checks")

    def test_failure_codes_are_reported_in_gate_order(self):
        session = self.passing_session()
        session["items"]["github-thread:THREAD_DONE"].pop("reply_evidence")
        session["items"]["local-finding:FIXED"].pop("validation_evidence")
        session["items"]["local-finding:OPEN"] = {
            "item_id": "local-finding:OPEN",
            "item_kind": "local_finding",
            "state": "open",
            "blocking": True,
        }

        result = self.evaluate(
            session,
            remote_threads=[
                {"id": "THREAD_DONE", "isResolved": True},
                {"id": "THREAD_OPEN", "isResolved": False},
            ],
            pending_reviews=[{"id": "review-agent", "state": "PENDING", "user": {"login": "agent-login"}}],
        )

        self.assertEqual(
            result.failure_codes,
            [
                "FINAL_GATE_UNRESOLVED_REMOTE_THREADS",
                "FINAL_GATE_MISSING_REPLY_EVIDENCE",
                "FINAL_GATE_PENDING_CURRENT_LOGIN_REVIEW",
                "FINAL_GATE_BLOCKING_LOCAL_ITEMS",
                "FINAL_GATE_MISSING_VALIDATION_EVIDENCE",
                "FINAL_GATE_LOGIC_VALIDATION_BLOCKING",
            ],
        )
        self.assertEqual(result.reason_code, "FINAL_GATE_UNRESOLVED_REMOTE_THREADS")

    def test_build_completion_summary_guidance_clean(self):
        from gh_address_cr.commands.final_gate import build_completion_summary_guidance, build_completion_summary_line
        result = self.evaluate(
            self.passing_session(),
            remote_threads=[{"id": "THREAD_DONE", "isResolved": True}],
        )
        telemetry_report = {
            "coverage_label": "complete",
            "total_events": 10,
            "success_rate": 100.0,
            "confidence": "high",
            "total_observed_duration_ms": 91234,
            "sources": [
                {"source": "runtime", "source_type": "runtime", "event_count": 2, "coverage_status": "available"},
                {"source": "codex", "source_type": "host-adapter", "event_count": 8, "coverage_status": "available"},
            ],
            "slowest_operations": [
                {"source": "codex", "operation": "run unit tests", "duration_ms": 89105, "status": "success"},
            ],
            "inefficiency_flags": [],
            "diagnostics": [],
            "report_artifact": "path/to/report.json",
        }
        guidance = build_completion_summary_guidance(result, telemetry_report, summary_path=None)
        from gh_address_cr.commands.final_gate import build_completion_summary_model
        readable = build_completion_summary_model(result, telemetry_report)["markdown"]
        self.assertIn("**gh-address-cr: PASSED**", readable)
        self.assertIn("| Unresolved threads | 0 |", readable)
        self.assertIn("| Checks | Not required |", readable)
        self.assertIn("**Telemetry**", readable)
        self.assertNotIn("```", readable)
        summary_line = build_completion_summary_line(result, telemetry_report)

        self.assertEqual(
            summary_line,
            "[gh-address-cr: PASSED | threads: 0 | reviews: 0 | checks: N/A | telemetry: complete/high (10 events, 100.0%) | sources: runtime 2; codex 8 | duration: 91.2s observed | slowest: run unit tests 89.1s success | issues: none]",
        )
        self.assertEqual(guidance.count(summary_line), 1)
        self.assertIn(readable, guidance)
        self.assertNotIn("```text", guidance)
        self.assertNotIn("Attention Items", guidance)
        self.assertNotIn("IMPLICATION PROMPT", guidance)

    def test_completion_summary_adds_bounded_lifecycle_advisory_when_eligible(self):
        from gh_address_cr.commands.final_gate import build_completion_summary_line

        result = self.evaluate(
            self.passing_session(),
            remote_threads=[{"id": "THREAD_DONE", "isResolved": True}],
        )
        telemetry_report = {
            "coverage_label": "complete",
            "total_events": 1,
            "success_rate": 100.0,
            "confidence": "high",
            "total_observed_duration_ms": 1000,
            "sources": [],
            "slowest_operations": [],
            "inefficiency_flags": [],
            "diagnostics": [],
            "report_artifact": "path/to/report.json",
        }
        lifecycle_report = {
            "aggregates": {
                "eligible_items": 2,
                "excluded_items": 1,
                "observed_to_verified_ms": {"median": 4500, "p90": 8000},
                "first_pass_verified_rate": {
                    "numerator": 1,
                    "denominator": 2,
                    "rate": 0.5,
                    "excluded": 1,
                },
            }
        }

        line = build_completion_summary_line(result, telemetry_report, lifecycle_report=lifecycle_report)

        self.assertIn(
            "lifecycle: 2 eligible/1 excluded, verified p50 4.5s, p90 8.0s, first-pass 1/2 (50.0%)",
            line,
        )

    def test_build_completion_summary_line_reports_runtime_only_telemetry_for_issue_103(self):
        from gh_address_cr.commands.final_gate import build_completion_summary_line, build_completion_summary_model
        result = self.evaluate(
            self.passing_session(),
            remote_threads=[{"id": "THREAD_DONE", "isResolved": True}],
        )
        telemetry_report = {
            "coverage_label": "runtime-only",
            "total_events": 2,
            "success_rate": 100.0,
            "confidence": "medium",
            "total_observed_duration_ms": 0,
            "sources": [
                {"source": "runtime", "source_type": "runtime", "event_count": 2, "coverage_status": "available"},
            ],
            "slowest_operations": [],
            "inefficiency_flags": [],
            "report_artifact": "path/to/report.json",
        }

        summary_line = build_completion_summary_line(result, telemetry_report)
        summary_model = build_completion_summary_model(result, telemetry_report)

        self.assertEqual(
            summary_line,
            "[gh-address-cr: PASSED | threads: 0 | reviews: 0 | checks: N/A | telemetry: runtime-only/medium (2 events, 100.0%; runtime only, no host import) | sources: runtime 2 | duration: no observed duration | slowest: none | issues: none]",
        )
        self.assertIn("host telemetry was not imported", summary_model["coverage_note"])
        self.assertIn("runtime command events only", summary_model["coverage_note"])

    def test_runtime_only_telemetry_does_not_trigger_abnormal_guidance(self):
        from gh_address_cr.commands.final_gate import build_completion_summary_guidance

        result = self.evaluate(
            self.passing_session(),
            remote_threads=[{"id": "THREAD_DONE", "isResolved": True}],
        )
        telemetry_report = {
            "coverage_label": "runtime-only",
            "total_events": 2,
            "success_rate": 100.0,
            "confidence": "medium",
            "inefficiency_flags": [],
            "report_artifact": "path/to/report.json",
        }

        guidance = build_completion_summary_guidance(result, telemetry_report, summary_path=None)

        self.assertNotIn("Attention Items & Implications", guidance)
        self.assertNotIn("IMPLICATION PROMPT", guidance)

    def test_build_completion_summary_line_renders_inefficiency_flags(self):
        from gh_address_cr.commands.final_gate import build_completion_summary_line
        result = self.evaluate(
            self.passing_session(),
            remote_threads=[{"id": "THREAD_DONE", "isResolved": True}],
        )
        telemetry_report = {
            "coverage_label": "partial",
            "total_events": 3,
            "success_rate": 66.7,
            "inefficiency_flags": ["excessive_loops", "repeated_failures"],
            "error_prone_operations": [
                {
                    "operation": "agent publish",
                    "events": 3,
                    "failures": 1,
                    "timeouts": 0,
                    "retries": 2,
                    "sources": ["runtime"],
                }
            ],
            "diagnostics": ["TELEMETRY_OVERHEAD_EXCEEDED"],
            "report_artifact": "path/to/report.json",
        }

        summary_line = build_completion_summary_line(result, telemetry_report)

        self.assertIn("issues: success 66.7%; flags: excessive_loops; repeated_failures", summary_line)
        self.assertIn("agent publish failures=1 timeouts=0 retries=2", summary_line)
        self.assertIn("diagnostics: TELEMETRY_OVERHEAD_EXCEEDED]", summary_line)

    def test_build_completion_summary_line_tolerates_malformed_telemetry_fields(self):
        from gh_address_cr.commands.final_gate import build_completion_summary_line
        result = self.evaluate(
            self.passing_session(),
            remote_threads=[{"id": "THREAD_DONE", "isResolved": True}],
        )
        telemetry_report = {
            "coverage_label": "partial",
            "total_events": "not-a-number",
            "success_rate": "also-not-a-number",
            "inefficiency_flags": "retry-loop",
            "report_artifact": "path/to/report.json",
        }

        summary_line = build_completion_summary_line(result, telemetry_report)

        self.assertEqual(
            summary_line,
            "[gh-address-cr: PASSED | threads: 0 | reviews: 0 | checks: N/A | telemetry: partial/medium (0 events, 0.0%) | sources: none | duration: no observed duration | slowest: none | issues: flags: retry-loop]",
        )

    def test_build_completion_summary_line_normalizes_non_finite_success_rate(self):
        from gh_address_cr.commands.final_gate import build_completion_summary_line

        result = self.evaluate(
            self.passing_session(),
            remote_threads=[{"id": "THREAD_DONE", "isResolved": True}],
        )
        telemetry_report = {
            "coverage_label": "partial",
            "total_events": 2,
            "success_rate": "NaN",
            "inefficiency_flags": [],
            "report_artifact": "path/to/report.json",
        }

        summary_line = build_completion_summary_line(result, telemetry_report)

        self.assertEqual(
            summary_line,
            "[gh-address-cr: PASSED | threads: 0 | reviews: 0 | checks: N/A | telemetry: partial/medium (2 events, 0.0%) | sources: none | duration: no observed duration | slowest: none | issues: success 0.0%]",
        )

    def test_build_completion_summary_line_normalizes_non_finite_total_events(self):
        from gh_address_cr.commands.final_gate import build_completion_summary_line

        result = self.evaluate(
            self.passing_session(),
            remote_threads=[{"id": "THREAD_DONE", "isResolved": True}],
        )
        telemetry_report = {
            "coverage_label": "partial",
            "total_events": float("inf"),
            "success_rate": 100.0,
            "inefficiency_flags": [],
            "report_artifact": "path/to/report.json",
        }

        summary_line = build_completion_summary_line(result, telemetry_report)

        self.assertEqual(
            summary_line,
            "[gh-address-cr: PASSED | threads: 0 | reviews: 0 | checks: N/A | telemetry: partial/medium (0 events, 100.0%) | sources: none | duration: no observed duration | slowest: none | issues: none]",
        )

    def test_build_completion_summary_line_reports_required_check_counts(self):
        from gh_address_cr.commands.final_gate import build_completion_summary_line
        result = self.evaluate(
            self.passing_session(),
            remote_threads=[{"id": "THREAD_DONE", "isResolved": True}],
            check_runs=[
                {"name": "unit", "state": "failure"},
                {"name": "lint", "state": "queued"},
                {"name": "docs", "state": "success"},
            ],
            check_requirement="all",
        )
        telemetry_report = {
            "coverage_label": "complete",
            "total_events": 4,
            "success_rate": 100.0,
            "inefficiency_flags": [],
            "report_artifact": "path/to/report.json",
        }

        summary_line = build_completion_summary_line(result, telemetry_report)

        self.assertEqual(
            summary_line,
            "[gh-address-cr: FAILED | threads: 0 | reviews: 0 | checks: 1/1 | telemetry: complete/high (4 events, 100.0%) | sources: none | duration: no observed duration | slowest: none | issues: none]",
        )

    def test_build_completion_summary_guidance_abnormal(self):
        from gh_address_cr.commands.final_gate import build_completion_summary_guidance
        result = self.evaluate(
            self.passing_session(),
            remote_threads=[{"id": "THREAD_OPEN", "isResolved": False}],
        )
        telemetry_report = {
            "coverage_label": "partial",
            "total_events": 5,
            "success_rate": 80.0,
            "inefficiency_flags": ["excessive_loops"],
            "report_artifact": "path/to/report.json",
        }
        guidance = build_completion_summary_guidance(result, telemetry_report, summary_path=None)

        self.assertIn("[gh-address-cr: FAILED | threads: 1 | reviews: 0 | checks: N/A | telemetry: partial/medium (5 events, 80.0%) | sources: none | duration: no observed duration | slowest: none | issues: success 80.0%; flags: excessive_loops]", guidance)
        self.assertIn("Gate FAILED: Do not send completion summary. Recommended status update:", guidance)
        self.assertIn("Attention Items & Implications", guidance)
        self.assertIn("IMPLICATION PROMPT", guidance)
        self.assertIn("incomplete telemetry coverage (partial)", guidance)
        self.assertIn("success rate below 100% (80.0%)", guidance)
        self.assertIn("inefficiency flags present (excessive_loops)", guidance)
        self.assertIn("unresolved threads/checks/blocking items (1 unresolved threads)", guidance)

    def test_completion_summary_guidance_reports_logic_validation_blockers(self):
        from gh_address_cr.commands.final_gate import build_completion_summary_guidance
        session = self.passing_session()
        session["items"]["github-thread:THREAD_DONE"]["classification_evidence"] = {"classification": "fix"}
        session["items"]["github-thread:THREAD_DONE"].pop("validation_evidence")

        result = self.evaluate(
            session,
            remote_threads=[{"id": "THREAD_DONE", "isResolved": True}],
        )
        telemetry_report = {
            "coverage_label": "complete",
            "total_events": 1,
            "success_rate": 100.0,
            "inefficiency_flags": [],
            "report_artifact": "path/to/report.json",
        }

        guidance = build_completion_summary_guidance(result, telemetry_report, summary_path=None)

        self.assertIn("Gate FAILED: Do not send completion summary. Recommended status update:", guidance)
        self.assertIn("1 blocking logic-validation signals", guidance)

    def test_logic_validation_blocker_next_action_points_to_validation_reconcile_command(self):
        session = self.passing_session()
        thread = session["items"]["github-thread:THREAD_DONE"]
        thread["state"] = "published"
        thread["status"] = "CLOSED"
        thread["decision"] = "fix"
        thread["classification_evidence"] = {"classification": "fix"}
        thread["reply_evidence"] = {"reply_url": "https://example.test/reply", "author_login": "agent-login"}
        thread.pop("validation_evidence")

        result = self.evaluate(
            session,
            remote_threads=[{"id": "THREAD_DONE", "isResolved": True}],
        )

        summary = result.to_machine_summary()
        self.assertEqual(summary["reason_code"], "FINAL_GATE_LOGIC_VALIDATION_BLOCKING")
        self.assertIn("agent evidence add", summary["next_action"])
        self.assertIn("--item-id github-thread:THREAD_DONE", summary["next_action"])

    def test_build_completion_summary_guidance_edge_cases(self):
        from gh_address_cr.commands.final_gate import build_completion_summary_guidance
        session = self.passing_session()
        # Make a thread missing reply evidence
        session["items"]["github-thread:THREAD_DONE"].pop("reply_evidence")
        # Make a local finding missing validation evidence
        session["items"]["local-finding:FIXED"].pop("validation_evidence")

        result = self.evaluate(
            session,
            remote_threads=[{"id": "THREAD_DONE", "isResolved": True}],
        )

        telemetry_report = {
            "coverage_label": "unavailable",
            "total_events": 0,
            "success_rate": 0.0,
            "inefficiency_flags": [],
            "report_artifact": "path/to/report.json",
        }
        guidance = build_completion_summary_guidance(result, telemetry_report, summary_path=None)

        self.assertIn("Gate FAILED: Do not send completion summary. Recommended status update:", guidance)
        self.assertNotIn("success rate below 100%", guidance)
        self.assertIn("1 threads missing reply", guidance)
        self.assertIn("1 local items missing validation", guidance)
        self.assertIn("Telemetry coverage is unavailable. No usable efficiency telemetry events exist for the current session.", guidance)
        self.assertIn("PR completion is blocked until all threads are resolved, reviews submitted, checks pass, reply/validation evidence is recorded, and all blocking items are addressed.", guidance)

        # Test runtime-only coverage label
        telemetry_report["coverage_label"] = "runtime-only"
        guidance_runtime = build_completion_summary_guidance(result, telemetry_report, summary_path=None)
        self.assertNotIn("Telemetry coverage is runtime-only.", guidance_runtime)

    def test_completion_summary_guidance_keeps_telemetry_degradation_fail_open(self):
        from gh_address_cr.commands.final_gate import build_completion_summary_guidance
        result = self.evaluate(
            self.passing_session(),
            remote_threads=[{"id": "THREAD_DONE", "isResolved": True}],
        )
        telemetry_report = {
            "coverage_label": "partial",
            "total_events": 1,
            "success_rate": 100.0,
            "inefficiency_flags": [],
            "diagnostics": ["TELEMETRY_OVERHEAD_EXCEEDED"],
            "report_artifact": "/tmp/efficiency-report.json",
        }

        guidance = build_completion_summary_guidance(result, telemetry_report, summary_path=None)

        self.assertTrue(result.passed)
        self.assertIn("telemetry: partial", guidance)
        self.assertIn("Telemetry diagnostics: TELEMETRY_OVERHEAD_EXCEEDED", guidance)

    def test_build_completion_summary_guidance_none_telemetry_fields(self):
        from gh_address_cr.commands.final_gate import build_completion_summary_guidance
        result = self.evaluate(
            self.passing_session(),
            remote_threads=[{"id": "THREAD_DONE", "isResolved": True}],
        )
        telemetry_report = {
            "coverage_label": None,
            "total_events": None,
            "success_rate": None,
            "inefficiency_flags": None,
            "report_artifact": None,
        }
        guidance = build_completion_summary_guidance(result, telemetry_report, summary_path=None)
        self.assertIn("[gh-address-cr: PASSED | threads: 0 | reviews: 0 | checks: N/A | telemetry: unavailable/low (0 events, 0.0%) | sources: none | duration: no observed duration | slowest: none | issues: none]", guidance)

    def test_build_completion_summary_guidance_tolerates_malformed_telemetry_fields(self):
        from gh_address_cr.commands.final_gate import build_completion_summary_guidance

        result = self.evaluate(
            self.passing_session(),
            remote_threads=[{"id": "THREAD_DONE", "isResolved": True}],
        )
        telemetry_report = {
            "coverage_label": "partial",
            "total_events": "NaN",
            "success_rate": "oops",
            "inefficiency_flags": "retry-loop",
            "diagnostics": "host telemetry degraded",
            "report_artifact": "report.json",
        }

        guidance = build_completion_summary_guidance(result, telemetry_report, summary_path=None)

        self.assertIn(
            "[gh-address-cr: PASSED | threads: 0 | reviews: 0 | checks: N/A | telemetry: partial/medium (0 events, 0.0%) | sources: none | duration: no observed duration | slowest: none | issues: flags: retry-loop; diagnostics: host telemetry degraded]",
            guidance,
        )
        self.assertIn("Telemetry diagnostics: host telemetry degraded", guidance)

    def test_build_completion_summary_guidance_filters_blank_inefficiency_flags(self):
        from gh_address_cr.commands.final_gate import build_completion_summary_guidance

        result = self.evaluate(
            self.passing_session(),
            remote_threads=[{"id": "THREAD_DONE", "isResolved": True}],
        )
        telemetry_report = {
            "coverage_label": "partial",
            "total_events": 1,
            "success_rate": 100.0,
            "inefficiency_flags": "",
            "diagnostics": "",
            "report_artifact": "report.json",
        }

        guidance = build_completion_summary_guidance(result, telemetry_report, summary_path=None)

        self.assertIn(
            "[gh-address-cr: PASSED | threads: 0 | reviews: 0 | checks: N/A | telemetry: partial/medium (1 events, 100.0%) | sources: none | duration: no observed duration | slowest: none | issues: none]",
            guidance,
        )
        self.assertNotIn("inefficiency flags present", guidance)

    def test_build_completion_summary_guidance_treats_falsey_scalar_list_fields_as_absent(self):
        from gh_address_cr.commands.final_gate import build_completion_summary_guidance

        result = self.evaluate(
            self.passing_session(),
            remote_threads=[{"id": "THREAD_DONE", "isResolved": True}],
        )
        telemetry_report = {
            "coverage_label": "partial",
            "total_events": 1,
            "success_rate": 100.0,
            "inefficiency_flags": False,
            "diagnostics": 0,
            "report_artifact": "report.json",
        }

        guidance = build_completion_summary_guidance(result, telemetry_report, summary_path=None)

        self.assertIn(
            "[gh-address-cr: PASSED | threads: 0 | reviews: 0 | checks: N/A | telemetry: partial/medium (1 events, 100.0%) | sources: none | duration: no observed duration | slowest: none | issues: none]",
            guidance,
        )
        self.assertNotIn("inefficiency flags present", guidance)
        self.assertNotIn("Telemetry diagnostics:", guidance)

    def test_disposition_counts_projection_and_reporting_are_advisory_only(self):
        from gh_address_cr.commands.final_gate import (
            build_completion_summary_model,
            emit_final_gate_result,
            write_native_final_gate_artifacts,
        )
        from gh_address_cr.core import paths as core_paths

        repo = "octo/example"
        pr_number = "77"
        session = {
            "repo": repo,
            "pr_number": pr_number,
            "items": {
                "github-thread:T_FIX": {
                    "item_id": "github-thread:T_FIX",
                    "item_kind": "github_thread",
                    "thread_id": "T_FIX",
                    "state": "published",
                    "status": "CLOSED",
                    "blocking": False,
                    "publish_resolution": "fix",
                    "reply_evidence": {"reply_url": "https://example.test/r/1", "author_login": "agent-login"},
                    "validation_commands": [{"command": "pytest", "result": "passed"}],
                },
                "github-thread:T_CLARIFY": {
                    "item_id": "github-thread:T_CLARIFY",
                    "item_kind": "github_thread",
                    "thread_id": "T_CLARIFY",
                    "state": "published",
                    "status": "CLOSED",
                    "blocking": False,
                    "publish_resolution": "clarify",
                    "reply_evidence": {"reply_url": "https://example.test/r/2", "author_login": "agent-login"},
                },
                "github-thread:T_DEFER": {
                    "item_id": "github-thread:T_DEFER",
                    "item_kind": "github_thread",
                    "thread_id": "T_DEFER",
                    "state": "published",
                    "status": "CLOSED",
                    "blocking": False,
                    "accepted_response": {"resolution": "defer"},
                    "reply_evidence": {"reply_url": "https://example.test/r/3", "author_login": "agent-login"},
                },
                "github-thread:T_REJECT": {
                    "item_id": "github-thread:T_REJECT",
                    "item_kind": "github_thread",
                    "thread_id": "T_REJECT",
                    "state": "published",
                    "status": "CLOSED",
                    "blocking": False,
                    "classification_evidence": {"classification": "reject", "note": "Out of contract."},
                    "reply_evidence": {"reply_url": "https://example.test/r/4", "author_login": "agent-login"},
                },
                "github-thread:T_HIST": {
                    "item_id": "github-thread:T_HIST",
                    "item_kind": "github_thread",
                    "thread_id": "T_HIST",
                    "state": "closed",
                    "status": "CLOSED",
                    "blocking": False,
                    "historical_remote_only": True,
                },
            },
        }
        remote_threads = [
            {"id": tid, "isResolved": True}
            for tid in ("T_FIX", "T_CLARIFY", "T_DEFER", "T_REJECT", "T_HIST")
        ]
        result = self.evaluate(session, remote_threads=remote_threads)

        self.assertTrue(result.passed)
        self.assertEqual(result.exit_code, 0)
        self.assertEqual(result.resolved_disposition_counts(), {"fix": 1, "clarify": 1, "defer": 1, "reject": 1})
        machine = result.to_machine_summary()
        self.assertEqual(machine["disposition_counts"], {"fix": 1, "clarify": 1, "defer": 1, "reject": 1})

        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"GH_ADDRESS_CR_STATE_DIR": tmp}, clear=False):
                core_paths.workspace_dir(repo, pr_number).mkdir(parents=True, exist_ok=True)
                summary_path, telemetry_report = write_native_final_gate_artifacts(repo, pr_number, "disp-audit", result)
                audit_text = summary_path.read_text(encoding="utf-8")
                self.assertIn("## Disposition Summary", audit_text)
                self.assertIn("- fix: 1", audit_text)
                self.assertIn("- clarify: 1", audit_text)
                self.assertIn("- defer: 1", audit_text)
                self.assertIn("- reject: 1", audit_text)

                model = build_completion_summary_model(result, telemetry_report)
                self.assertEqual(model["disposition_summary"], "fix=1, clarify=1, defer=1, reject=1")
                self.assertIn("dispositions: fix=1, clarify=1, defer=1, reject=1", model["line"])
                self.assertIn("- **Dispositions**: fix=1, clarify=1, defer=1, reject=1", model["markdown"])

                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    emit_final_gate_result(result, summary_path=summary_path, telemetry_report=telemetry_report)
                self.assertIn("Dispositions: fix=1, clarify=1, defer=1, reject=1", buf.getvalue())

    def test_all_fix_dispositions_never_block_final_gate(self):
        session = {
            "repo": "octo/example",
            "pr_number": "77",
            "items": {
                f"github-thread:T_{idx}": {
                    "item_id": f"github-thread:T_{idx}",
                    "item_kind": "github_thread",
                    "thread_id": f"T_{idx}",
                    "state": "published",
                    "status": "CLOSED",
                    "blocking": False,
                    "publish_resolution": "fix",
                    "reply_evidence": {"reply_url": f"https://example.test/r/{idx}", "author_login": "agent-login"},
                    "validation_commands": [{"command": "pytest", "result": "passed"}],
                }
                for idx in range(3)
            },
        }
        result = self.evaluate(
            session,
            remote_threads=[{"id": f"T_{idx}", "isResolved": True} for idx in range(3)],
        )

        self.assertTrue(result.passed)
        self.assertEqual(result.exit_code, 0)
        self.assertEqual(result.resolved_disposition_counts(), {"fix": 3, "clarify": 0, "defer": 0, "reject": 0})

    def test_final_gate_emits_low_cardinality_disposition_span_event(self):
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

        from gh_address_cr.commands.final_gate import _emit_final_gate_dispositions_telemetry

        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        tracer = provider.get_tracer("test_final_gate_dispositions")

        with tracer.start_as_current_span("gh-address-cr.cli"):
            _emit_final_gate_dispositions_telemetry(
                {"fix": 2, "clarify": 1, "defer": 0, "reject": 3},
                checks_evaluated=False,
            )

        spans = exporter.get_finished_spans()
        self.assertEqual(len(spans), 1)
        events = [e for e in spans[0].events if e.name == "gh_address_cr.final_gate.dispositions"]
        self.assertEqual(len(events), 1)
        self.assertEqual(
            dict(events[0].attributes or {}),
            {
                "gh_address_cr.disposition.fix_count": 2,
                "gh_address_cr.disposition.clarify_count": 1,
                "gh_address_cr.disposition.defer_count": 0,
                "gh_address_cr.disposition.reject_count": 3,
                "gh_address_cr.final_gate.checks_evaluated": False,
            },
        )

    def test_disposition_counts_prefer_accepted_local_resolution_over_classification(self):
        session = {
            "repo": "octo/example",
            "pr_number": "77",
            "items": {
                "local-finding:1": {
                    "item_id": "local-finding:1",
                    "item_kind": "local_finding",
                    "state": "reject",
                    "status": "DROPPED",
                    "blocking": False,
                    "handled": True,
                    "classification_evidence": {"classification": "fix"},
                },
                "local-finding:2": {
                    "item_id": "local-finding:2",
                    "item_kind": "local_finding",
                    "state": "fixed",
                    "status": "CLOSED",
                    "blocking": False,
                    "handled": True,
                    "classification_evidence": {"classification": "defer"},
                    "validation_evidence": [{"command": "pytest", "result": "passed"}],
                },
            },
        }
        result = self.evaluate(session)
        self.assertTrue(result.passed)
        self.assertEqual(result.resolved_disposition_counts(), {"fix": 1, "clarify": 0, "defer": 0, "reject": 1})

    def test_final_gate_advisory_note_when_checks_not_evaluated(self):
        from gh_address_cr.commands.final_gate import (
            build_completion_summary_guidance,
            emit_final_gate_result,
            emit_stack_final_gate_result,
            write_native_final_gate_artifacts,
            write_stack_final_gate_artifacts,
        )
        from gh_address_cr.core.gate import CHECKS_NOT_EVALUATED_ADVISORY
        from gh_address_cr.core.runtime_kernel.stack import unavailable_stack_context
        from gh_address_cr.core.stack_gate import StackGateResult

        result = self.evaluate(
            self.passing_session(),
            remote_threads=[{"id": "THREAD_DONE", "isResolved": True}],
        )
        self.assertTrue(result.passed)
        self.assertEqual(result.exit_code, 0)
        self.assertEqual(result.advisory_notes(), [CHECKS_NOT_EVALUATED_ADVISORY])
        self.assertEqual(result.to_machine_summary()["advisory_notes"], [CHECKS_NOT_EVALUATED_ADVISORY])

        with tempfile.TemporaryDirectory() as tmp:
            with patch("gh_address_cr.core.paths.state_dir", return_value=Path(tmp)):
                summary_path, telemetry_report = write_native_final_gate_artifacts(
                    "octo/example", "77", "default", result
                )
                summary_text = summary_path.read_text(encoding="utf-8")
                self.assertIn("## Advisory Notes", summary_text)
                self.assertIn(CHECKS_NOT_EVALUATED_ADVISORY, summary_text)

                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    emit_final_gate_result(result, summary_path=summary_path, telemetry_report=telemetry_report)
                human_out = buf.getvalue()
                self.assertIn("PR checks: not evaluated", human_out)
                self.assertIn(f"Note: {CHECKS_NOT_EVALUATED_ADVISORY}", human_out)

                clean_telemetry = {
                    "coverage_label": "complete",
                    "total_events": 1,
                    "success_rate": 100.0,
                    "confidence": "high",
                    "sources": [{"source": "runtime", "event_count": 1}],
                    "total_observed_duration_ms": 100,
                    "slowest_operations": [],
                    "error_prone_operations": [],
                    "inefficiency_flags": [],
                    "diagnostics": [],
                    "report_artifact": str(summary_path.parent / "efficiency-report.json"),
                }
                guidance = build_completion_summary_guidance(result, clean_telemetry, summary_path=summary_path)
                self.assertNotIn("Attention Items", guidance)
                self.assertNotIn("IMPLICATION PROMPT", guidance)

                stack_result = StackGateResult(
                    repo="octo/example",
                    selected_pr_number="77",
                    stack_context=unavailable_stack_context("octo/example", "77"),
                    covered_pr_numbers=("77",),
                    member_outcomes=(),
                    check_requirement=None,
                )
                self.assertEqual(stack_result.to_machine_summary()["advisory_notes"], [CHECKS_NOT_EVALUATED_ADVISORY])
                stack_artifact, stack_telemetry = write_stack_final_gate_artifacts(
                    "octo/example", "77", "default", stack_result
                )
                self.assertIn("## Advisory Notes", stack_artifact.read_text(encoding="utf-8"))
                stack_buf = io.StringIO()
                with contextlib.redirect_stdout(stack_buf):
                    emit_stack_final_gate_result(stack_result, stack_artifact, stack_telemetry)
                self.assertIn(f"Note: {CHECKS_NOT_EVALUATED_ADVISORY}", stack_buf.getvalue())

    def test_final_gate_omits_checks_advisory_when_checks_required(self):
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

        from gh_address_cr.commands.final_gate import (
            _emit_final_gate_dispositions_telemetry,
            emit_final_gate_result,
            write_native_final_gate_artifacts,
        )

        result = self.evaluate(
            self.passing_session(),
            remote_threads=[{"id": "THREAD_DONE", "isResolved": True}],
            check_runs=[{"name": "ci", "state": "SUCCESS", "bucket": "pass"}],
            check_requirement="all",
        )
        self.assertTrue(result.passed)
        self.assertEqual(result.advisory_notes(), [])
        self.assertEqual(result.to_machine_summary()["advisory_notes"], [])

        with tempfile.TemporaryDirectory() as tmp:
            with patch("gh_address_cr.core.paths.state_dir", return_value=Path(tmp)):
                summary_path, telemetry_report = write_native_final_gate_artifacts(
                    "octo/example", "77", "default", result
                )
                self.assertNotIn("## Advisory Notes", summary_path.read_text(encoding="utf-8"))

                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    emit_final_gate_result(result, summary_path=summary_path, telemetry_report=telemetry_report)
                human_out = buf.getvalue()
                self.assertNotIn("PR checks: not evaluated", human_out)
                self.assertNotIn("Note: PR checks were not evaluated", human_out)

        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        tracer = provider.get_tracer("test_final_gate_checks_evaluated")
        with tracer.start_as_current_span("gh-address-cr.cli"):
            _emit_final_gate_dispositions_telemetry({"fix": 1}, checks_evaluated=True)
        events = [e for e in exporter.get_finished_spans()[0].events if e.name == "gh_address_cr.final_gate.dispositions"]
        self.assertEqual(len(events), 1)
        self.assertTrue((events[0].attributes or {})["gh_address_cr.final_gate.checks_evaluated"])

    def test_stack_gate_checks_evaluated_requires_member_evaluation_evidence(self):
        from gh_address_cr.core.runtime_kernel.stack import unavailable_stack_context
        from gh_address_cr.core.stack_gate import StackGateResult

        ctx = unavailable_stack_context("octo/example", "77")
        unavailable = StackGateResult(
            repo="octo/example",
            selected_pr_number="77",
            stack_context=ctx,
            covered_pr_numbers=(),
            member_outcomes=(),
            check_requirement="all",
            reason_code="STACK_CONTEXT_UNAVAILABLE",
        )
        self.assertFalse(unavailable.checks_evaluated)

        preflight_blocked = StackGateResult(
            repo="octo/example",
            selected_pr_number="77",
            stack_context=ctx,
            covered_pr_numbers=("77",),
            member_outcomes=({"pr_number": "77", "counts": {}},),
            check_requirement="all",
            reason_code="STACK_MEMBER_SESSION_MISSING",
            first_blocked_pr_number="77",
        )
        self.assertFalse(preflight_blocked.checks_evaluated)

        evaluated = StackGateResult(
            repo="octo/example",
            selected_pr_number="77",
            stack_context=ctx,
            covered_pr_numbers=("77",),
            member_outcomes=({"pr_number": "77", "counts": {"pr_checks_count": 2}},),
            check_requirement="all",
        )
        self.assertTrue(evaluated.checks_evaluated)

    def test_blocked_stack_gate_emits_checks_advisory_and_preserves_exit_code(self):
        from gh_address_cr.commands.final_gate import (
            emit_stack_final_gate_result,
            write_stack_final_gate_artifacts,
        )
        from gh_address_cr.core.gate import CHECKS_NOT_EVALUATED_ADVISORY
        from gh_address_cr.core.runtime_kernel.stack import unavailable_stack_context
        from gh_address_cr.core.stack_gate import StackGateResult

        blocked = StackGateResult(
            repo="octo/example",
            selected_pr_number="77",
            stack_context=unavailable_stack_context("octo/example", "77"),
            covered_pr_numbers=("77",),
            member_outcomes=({"pr_number": "77", "counts": {}, "reason_code": "STACK_MEMBER_SESSION_MISSING"},),
            check_requirement=None,
            reason_code="STACK_MEMBER_SESSION_MISSING",
            first_blocked_pr_number="77",
        )
        self.assertFalse(blocked.passed)
        self.assertEqual(blocked.exit_code, 5)
        self.assertEqual(blocked.advisory_notes(), [CHECKS_NOT_EVALUATED_ADVISORY])
        with tempfile.TemporaryDirectory() as tmp:
            with patch("gh_address_cr.core.paths.state_dir", return_value=Path(tmp)):
                artifact, telemetry = write_stack_final_gate_artifacts("octo/example", "77", "default", blocked)
                self.assertIn("## Advisory Notes", artifact.read_text(encoding="utf-8"))
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    emit_stack_final_gate_result(blocked, artifact, telemetry)
                self.assertIn(f"Note: {CHECKS_NOT_EVALUATED_ADVISORY}", buf.getvalue())

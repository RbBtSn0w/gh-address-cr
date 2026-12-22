"""Regression tests for the resolved-thread validation-evidence gap (#142 follow-up).

A GitHub review thread classified ``fix`` and then resolved out-of-band (manual
``Resolve``, reviewer dismiss, or auto-outdated) leaves the session with no
item-level validation evidence. ``final-gate``'s logic-validation keeps blocking
with ``missing_required_evidence`` and no claim path can attach it
(``agent resolve --stale`` returns ``NO_MATCHING_GITHUB_THREADS`` once resolved).

``agent evidence add --item-id ... --validation ...`` (no ``--reply-url``, no
``--name``) ingests that validation evidence so the gate can reconcile it.
"""

import json
import os
import tempfile
import unittest
from unittest.mock import patch

from gh_address_cr.core.logic_validation import generate_logic_validation_signals
from tests.helpers import PythonScriptTestCase
from tests.test_control_plane_workflow import open_item


def _resolved_fix_thread(thread_id: str = "PRRT_recon") -> dict:
    """A github_thread classified fix and resolved out-of-band, missing validation."""
    item = open_item(
        f"github-thread:{thread_id}",
        item_kind="github_thread",
        source="github",
        path="src/recon.py",
        body="Please fix this concern.",
        state="closed",
        status="CLOSED",
        thread_id=thread_id,
    )
    item["decision"] = "fix"
    item["reply_posted"] = True
    item["reply_evidence"] = {"reply_url": "https://x/y#1", "author_login": "agent-login"}
    item["classification_evidence"] = {"classification": "fix", "note": "Fixed in commit abc1234."}
    return item


class ResolvedThreadValidationGapReproTest(unittest.TestCase):
    def test_logic_validation_blocks_resolved_fix_thread_without_validation(self):
        """REPRODUCE: the gap surfaces as a blocking logic-validation signal."""
        session = {"items": {it["item_id"]: it for it in [_resolved_fix_thread()]}}
        signals = generate_logic_validation_signals(session)
        blocking = [s for s in signals if s.gate_effect == "blocking"]
        self.assertTrue(blocking, "expected a blocking signal for the unreconciled thread")
        self.assertEqual(blocking[0].signal_type, "missing_required_evidence")

    def test_attaching_validation_evidence_clears_the_signal(self):
        """The recorded shape (``item['validation_evidence']``) clears the block."""
        item = _resolved_fix_thread()
        item["validation_evidence"] = [{"command": "python3 -m unittest", "result": "passed"}]
        session = {"items": {item["item_id"]: item}}
        blocking = [s for s in generate_logic_validation_signals(session) if s.gate_effect == "blocking"]
        self.assertEqual(blocking, [])


class ValidationEvidenceIngestTest(PythonScriptTestCase):
    def write_session(self, *, items):
        self.workspace_dir().mkdir(parents=True, exist_ok=True)
        payload = {
            "session_id": "session_recon",
            "repo": self.repo,
            "pr_number": self.pr,
            "status": "WAITING_FOR_GATE",
            "items": {item["item_id"]: item for item in items},
            "leases": {},
            "ledger_path": str(self.workspace_dir() / "evidence.jsonl"),
            "metrics": {},
        }
        self.session_file().write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")

    def load_session(self):
        from gh_address_cr.core.session import load_session

        return load_session(self.repo, self.pr)

    def ledger_rows(self):
        ledger = self.workspace_dir() / "evidence.jsonl"
        if not ledger.exists():
            return []
        return [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines() if line.strip()]

    def _add_validation(self, *extra):
        return self.run_runtime_module(
            "agent",
            "evidence",
            "add",
            self.repo,
            self.pr,
            "--item-id",
            "github-thread:PRRT_recon",
            "--commit",
            "abc1234",
            "--files",
            "src/recon.py",
            *extra,
        )

    def test_evidence_add_item_id_records_validation_and_clears_gate(self):
        self.write_session(items=[_resolved_fix_thread()])

        result = self._add_validation("--validation", "python3 -m unittest=passed")
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["status"], "VALIDATION_EVIDENCE_RECORDED")

        session = self.load_session()
        item = session["items"]["github-thread:PRRT_recon"]
        self.assertTrue(item.get("validation_evidence"))

        # Gate-equivalent: the blocking signal is gone.
        blocking = [s for s in generate_logic_validation_signals(session) if s.gate_effect == "blocking"]
        self.assertEqual(blocking, [])

        self.assertIn("validation_evidence_recorded", [r.get("event_type") for r in self.ledger_rows()])

    REPLY_URL = "https://github.com/octo/example/pull/77#discussion_r1"

    def test_reply_url_with_validation_records_both_and_clears_gate(self):
        """One call reconciles a thread closed out-of-band (app-store-creative#8, ACT-03)."""
        self.write_session(items=[_resolved_fix_thread()])

        result = self._add_validation(
            "--validation", "python3 -m unittest=passed",
            "--reply-url", self.REPLY_URL,
            "--author-login", "agent-login",
        )

        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["status"], "REPLY_AND_VALIDATION_EVIDENCE_RECORDED")
        self.assertEqual(payload["validation_evidence"]["status"], "VALIDATION_EVIDENCE_RECORDED")
        self.assertEqual(payload["reply_evidence"]["status"], "REPLY_EVIDENCE_RECORDED")
        item = self.load_session()["items"]["github-thread:PRRT_recon"]
        self.assertTrue(item.get("validation_evidence"))
        self.assertEqual(item["reply_evidence"]["reply_url"], self.REPLY_URL)
        blocking = [s for s in generate_logic_validation_signals(self.load_session()) if s.gate_effect == "blocking"]
        self.assertEqual(blocking, [])

    def test_reply_url_with_incomplete_validation_records_nothing(self):
        """Validation arguments next to --reply-url are never dropped silently."""
        self.write_session(items=[_resolved_fix_thread()])

        result = self.run_runtime_module(
            "agent", "evidence", "add", self.repo, self.pr,
            "--item-id", "github-thread:PRRT_recon",
            "--commit", "abc1234",
            "--reply-url", self.REPLY_URL,
            "--author-login", "agent-login",
        )

        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertEqual(json.loads(result.stdout)["reason_code"], "MISSING_VALIDATION_FILES")
        item = self.load_session()["items"]["github-thread:PRRT_recon"]
        self.assertNotEqual(
            (item.get("reply_evidence") or {}).get("reply_url"),
            self.REPLY_URL,
            "nothing may be recorded when part of the input is rejected",
        )
        self.assertFalse(item.get("validation_evidence"))

    def test_reply_url_alone_keeps_recording_reply_evidence_only(self):
        self.write_session(items=[_resolved_fix_thread()])

        result = self.run_runtime_module(
            "agent", "evidence", "add", self.repo, self.pr,
            "--item-id", "github-thread:PRRT_recon",
            "--reply-url", self.REPLY_URL,
            "--author-login", "agent-login",
        )

        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual(json.loads(result.stdout)["status"], "REPLY_EVIDENCE_RECORDED")

    def test_resolve_on_a_thread_closed_remotely_leaves_no_classification(self):
        """`agent resolve` used to record `decision: fix` and then fail with NO_ELIGIBLE_ITEM,
        which made the gate demand validation evidence (app-store-creative#8, ACT-04)."""
        closed_unclassified = open_item(
            "github-thread:PRRT_recon",
            item_kind="github_thread",
            source="github",
            path="src/recon.py",
            body="Unused import.",
            state="closed",
            status="CLOSED",
            thread_id="PRRT_recon",
        )
        self.write_session(items=[closed_unclassified])

        result = self.run_runtime_module(
            "agent", "resolve", self.repo, self.pr, "github-thread:PRRT_recon",
            "--disposition", "fix",
            "--commit", "abc1234",
            "--files", "src/recon.py",
            "--summary", "Removed the import.",
            "--why", "It was unused.",
            "--validation", "python3 -m unittest=passed",
        )

        self.assertEqual(result.returncode, 4, result.stdout)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["reason_code"], "THREAD_ALREADY_RESOLVED")
        # The runtime posts the missing reply itself (Spec 039 Q2) instead of asking for an out-of-band one.
        self.assertIn(
            f"gh-address-cr agent resolve {self.repo} {self.pr} github-thread:PRRT_recon --closed",
            payload["next_action"],
        )
        item = self.load_session()["items"]["github-thread:PRRT_recon"]
        self.assertNotIn("decision", item)
        self.assertNotIn("classification_evidence", item)

    def test_failing_validation_result_is_rejected(self):
        """A failing verdict must not satisfy the gate (#117 carried forward)."""
        self.write_session(items=[_resolved_fix_thread()])
        result = self._add_validation("--validation", "python3 -m unittest=failed")
        self.assertEqual(result.returncode, 2, result.stdout)
        self.assertEqual(json.loads(result.stdout)["reason_code"], "VALIDATION_EVIDENCE_NOT_SUCCESS")

    def test_open_thread_is_rejected_not_a_resolve_backdoor(self):
        """Ingest is reconcile-only: an open (claimable) thread must be rejected."""
        open_thread = open_item(
            "github-thread:PRRT_recon",
            item_kind="github_thread",
            source="github",
            path="src/recon.py",
            body="Open concern.",
            state="open",
            status="OPEN",
            thread_id="PRRT_recon",
        )
        self.write_session(items=[open_thread])
        result = self._add_validation("--validation", "python3 -m unittest=passed")
        self.assertEqual(result.returncode, 4, result.stdout)
        self.assertEqual(json.loads(result.stdout)["reason_code"], "THREAD_NOT_TERMINAL")


class StackedValidationEvidenceIngestTest(unittest.TestCase):
    def test_invalid_item_is_rejected_before_stack_discovery(self):
        from gh_address_cr.core import workflow
        from gh_address_cr.core.errors import WorkflowError
        from gh_address_cr.core.session import SessionManager

        class NoNetworkClient:
            calls = 0

            def get_stack_context(self, repo, pr_number):
                self.calls += 1
                raise AssertionError("invalid item must fail before stack discovery")

        repo = "octo/example"
        pr_number = "102"
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"GH_ADDRESS_CR_STATE_DIR": tmp}, clear=False):
                SessionManager(repo, pr_number).save(
                    SessionManager(repo, pr_number).create(status="WAITING_FOR_GATE")
                )

                client = NoNetworkClient()
                with self.assertRaises(WorkflowError) as caught:
                    workflow.record_validation_evidence(
                        repo,
                        pr_number,
                        item_id="local:missing",
                        commit_hash="abc1234",
                        files=["src/recon.py"],
                        validation_commands=[{"command": "unit", "result": "passed"}],
                        github_client=client,
                    )

                self.assertEqual(caught.exception.reason_code, "UNKNOWN_VALIDATION_ITEM")
                self.assertEqual(client.calls, 0)

    def test_terminal_local_finding_accepts_revision_bound_validation(self):
        from gh_address_cr.core import workflow
        from gh_address_cr.core.runtime_kernel.stack import project_stack_context
        from gh_address_cr.core.session import SessionManager
        from tests.helpers import stack_observation

        class StackClient:
            def get_stack_context(self, repo, pr_number):
                return project_stack_context(stack_observation(selected_pr_number=pr_number))

        repo = "octo/example"
        pr_number = "102"
        item = {
            "item_id": "local:fixed",
            "item_kind": "local_finding",
            "source": "code-review",
            "state": "fixed",
            "status": "CLOSED",
            "blocking": False,
        }
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"GH_ADDRESS_CR_STATE_DIR": tmp}, clear=False):
                manager = SessionManager(repo, pr_number)
                session = manager.create(status="WAITING_FOR_GATE")
                session["items"] = {item["item_id"]: item}
                manager.save(session)

                result = workflow.record_validation_evidence(
                    repo,
                    pr_number,
                    item_id=item["item_id"],
                    commit_hash="abc1234",
                    files=["src/recon.py"],
                    validation_commands=[{"command": "unit", "result": "passed"}],
                    github_client=StackClient(),
                )

                self.assertEqual(result["item_kind"], "local_finding")
                persisted = manager.load()["items"][item["item_id"]]
                self.assertEqual(persisted["revision_binding"]["head_oid"], "2" * 40)

    def test_manual_evidence_discovers_current_stack_without_cached_context(self):
        from gh_address_cr.core import workflow
        from gh_address_cr.core.runtime_kernel.stack import project_stack_context
        from gh_address_cr.core.session import SessionManager
        from tests.helpers import stack_observation

        class StackClient:
            def get_stack_context(self, repo, pr_number):
                return project_stack_context(stack_observation(selected_pr_number=pr_number))

        repo = "octo/example"
        pr_number = "102"
        item = _resolved_fix_thread()
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"GH_ADDRESS_CR_STATE_DIR": tmp}, clear=False):
                manager = SessionManager(repo, pr_number)
                session = manager.create(status="WAITING_FOR_GATE")
                session["items"] = {item["item_id"]: item}
                manager.save(session)

                result = workflow.record_validation_evidence(
                    repo,
                    pr_number,
                    item_id=item["item_id"],
                    commit_hash="abc1234",
                    files=["src/recon.py"],
                    validation_commands=[{"command": "unit", "result": "passed"}],
                    github_client=StackClient(),
                )

                self.assertEqual(result["revision_binding"]["pr_number"], pr_number)
                persisted = manager.load()["items"][item["item_id"]]
                self.assertEqual(persisted["revision_binding"]["head_oid"], "2" * 40)


if __name__ == "__main__":
    unittest.main()

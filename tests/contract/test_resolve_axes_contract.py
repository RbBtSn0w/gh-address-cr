"""Contract tests for the orthogonal `agent resolve` axes (spec 029).

Enumerates the (disposition x selection x condition) product and asserts:
- every valid cross-axis cell resolves via the expected primitive (SC-002/SC-003)
- every same-axis conflict / incoherent-evidence cell yields exactly one
  directive reason code (C-A3, C-A4)

T008/T009 fill the (single x reject x fresh) and (single x clarify x stale)
cells that #204 previously rejected. T011 locks in final-gate authority and
lease-ownership semantics for the decline path. The full cross-axis product
(T017) is US2 scope.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from unittest.mock import patch

from tests.helpers import PythonScriptTestCase
from tests.test_control_plane_workflow import github_thread
from tests.test_native_workflow import UnstackedGitHubClient, open_item, stale_github_thread_item

DISPOSITIONS = ("fix", "trivial", "reject", "clarify", "defer")
SELECTIONS = ("single", "files", "batch")
CONDITIONS = ("fresh", "stale")


class ResolveAxesEnumerationTest(unittest.TestCase):
    """Scaffold: enumerates the product for reference; no assertions yet."""

    def test_product_is_fully_enumerable(self):
        cells = [
            (d, s, c) for d in DISPOSITIONS for s in SELECTIONS for c in CONDITIONS
        ]
        self.assertEqual(len(cells), len(DISPOSITIONS) * len(SELECTIONS) * len(CONDITIONS))


class SingleItemDeclineAxesCLITest(PythonScriptTestCase):
    """T008/T009: drive the real CLI dispatch, not the validators directly.

    The bug #204 fixes lives in the outer `selected_modes` gate, which a
    validator-only unit test would not exercise.
    """

    REASON = "This nit is a style preference, not a defect; declining with rationale."

    def write_session(self, *, items):
        self.workspace_dir().mkdir(parents=True, exist_ok=True)
        payload = {
            "session_id": "session_axes",
            "repo": self.repo,
            "pr_number": self.pr,
            "status": "WAITING_FOR_FIX",
            "items": {item["item_id"]: item for item in items},
            "leases": {},
            "ledger_path": str(self.workspace_dir() / "evidence.jsonl"),
            "metrics": {"blocking_items_count": len(items)},
        }
        self.session_file().write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")

    def load_session(self):
        from gh_address_cr.core.session import load_session

        return load_session(self.repo, self.pr)

    def test_single_disposition_reject_on_fresh_thread(self):
        # (single x reject x fresh): the flagship #204 cell.
        self.write_session(items=[github_thread("github-thread:fresh1")])

        result = self.run_runtime_module(
            "agent", "resolve", self.repo, self.pr,
            "github-thread:fresh1",
            "--disposition", "reject",
            "--why", self.REASON,
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["item_id"], "github-thread:fresh1")
        session = self.load_session()
        item = session["items"]["github-thread:fresh1"]
        self.assertEqual(item["state"], "publish_ready")
        self.assertEqual(item["publish_resolution"], "reject")

    def test_single_disposition_clarify_on_stale_thread(self):
        # (single x clarify x stale): previously blocked by the flat
        # selected_modes list treating --stale and --clarify as competing
        # "modes" instead of independent axes (R-1/C-A2).
        self.write_session(items=[stale_github_thread_item("github-thread:stale1")])

        result = self.run_runtime_module(
            "agent", "resolve", self.repo, self.pr,
            "github-thread:stale1",
            "--disposition", "clarify",
            "--stale",
            "--why", self.REASON,
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["item_id"], "github-thread:stale1")
        session = self.load_session()
        item = session["items"]["github-thread:stale1"]
        self.assertEqual(item["state"], "publish_ready")
        self.assertEqual(item["publish_resolution"], "clarify")

    def test_single_disposition_defer_on_stale_thread(self):
        self.write_session(items=[stale_github_thread_item("github-thread:stale-defer")])

        result = self.run_runtime_module(
            "agent", "resolve", self.repo, self.pr,
            "github-thread:stale-defer",
            "--disposition", "defer",
            "--stale",
            "--why", self.REASON,
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        item = self.load_session()["items"]["github-thread:stale-defer"]
        self.assertEqual(item["state"], "publish_ready")
        self.assertEqual(item["publish_resolution"], "defer")


class DeclineFinalGateAndLeaseTest(unittest.TestCase):
    """T011: final-gate authority and lease-ownership hold for decline too."""

    def _write_session(self, repo, pr_number, item):
        from gh_address_cr.core.session import SessionManager

        manager = SessionManager(repo, pr_number)
        session = manager.create(status="WAITING_FOR_CLASSIFICATION")
        session["items"] = {item["item_id"]: item}
        manager.save(session)
        return manager

    def test_decline_reaches_final_gate_pass(self):
        from gh_address_cr.core import gate, publisher, workflow

        class FakeGitHubClient(UnstackedGitHubClient):
            def __init__(self):
                self.replies = []
                self.resolved = []

            def post_reply(self, repo, pr_number, thread_id, body):
                self.replies.append((repo, pr_number, thread_id, body))
                return "https://github.test/reply/decline"

            def resolve_thread(self, repo, pr_number, thread_id):
                self.resolved.append((repo, pr_number, thread_id))
                return True

        repo = "owner/repo"
        pr_number = "509"
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"GH_ADDRESS_CR_STATE_DIR": tmp}, clear=False):
                manager = self._write_session(
                    repo, pr_number, stale_github_thread_item("github-thread:THREAD_DECLINE")
                )

                client = FakeGitHubClient()
                workflow.decline_item(
                    repo, pr_number,
                    item_id="github-thread:THREAD_DECLINE",
                    agent_id="fixer-1",
                    resolution="reject",
                    why="Style preference only; not a defect.",
                    github_client=client,
                )
                published = publisher.publish_github_thread_responses(
                    repo, pr_number, agent_id="fixer-1", github_client=client,
                )
                result = gate.evaluate_final_gate(
                    manager.load(),
                    remote_threads=[{"id": "THREAD_DECLINE", "isResolved": True}],
                    current_login="fixer-1",
                )

                self.assertEqual(published["status"], "PUBLISH_COMPLETE")
                self.assertEqual(result.counts["unresolved_github_threads_count"], 0)
                self.assertEqual(result.counts["blocking_items_count"], 0)
                self.assertEqual(result.counts["github_threads_missing_reply_count"], 0)

    def test_publish_events_are_stamped_after_the_acceptance_they_publish(self):
        # Spec 042: a stamp taken before the publisher's GitHub reads could predate an acceptance
        # that landed meanwhile, projecting as verified-before-addressed in cr-metrics.
        import glob
        from datetime import datetime, timedelta, timezone

        from gh_address_cr.core import publisher, workflow

        class FakeGitHubClient(UnstackedGitHubClient):
            def post_reply(self, repo, pr_number, thread_id, body):
                return "https://github.test/reply/stamp-order"

            def resolve_thread(self, repo, pr_number, thread_id):
                return True

        base = datetime(2026, 10, 9, 14, 53, 18, tzinfo=timezone.utc)
        clock = {"offset": timedelta(0)}

        def fake_now(value):
            return value if value is not None else base + clock["offset"]

        original_build = publisher._build_publish_plans

        def slow_build(*args, **kwargs):
            clock["offset"] += timedelta(seconds=5)
            return original_build(*args, **kwargs)

        repo, pr_number = "owner/repo", "513"
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"GH_ADDRESS_CR_STATE_DIR": tmp}, clear=False):
                self._write_session(repo, pr_number, github_thread("github-thread:THREAD_STAMP"))
                client = FakeGitHubClient()
                workflow.decline_item(
                    repo,
                    pr_number,
                    item_id="github-thread:THREAD_STAMP",
                    agent_id="fixer-1",
                    resolution="reject",
                    why="Style preference only; not a defect.",
                    github_client=client,
                )
                with (
                    patch.object(publisher, "_coerce_now", fake_now),
                    patch.object(publisher, "_build_publish_plans", slow_build),
                ):
                    publisher.publish_github_thread_responses(
                        repo, pr_number, agent_id="fixer-1", github_client=client
                    )

                events = []
                for path in glob.glob(tmp + "/**/evidence.jsonl", recursive=True):
                    with open(path, encoding="utf-8") as handle:
                        events.extend(json.loads(line) for line in handle if line.strip())
                published = [e for e in events if e["event_type"] == "response_published"]
                self.assertEqual(len(published), 1)
                stamped = datetime.fromisoformat(published[0]["timestamp"].replace("Z", "+00:00"))
                self.assertGreaterEqual(stamped, base + timedelta(seconds=5))

    def _assert_single_decline_with_publish(self, resolution):
        # #273: single-item decline accepts --publish like the files path does.
        # Its submit shortcut is fix-only, so decline_item publishes through the
        # publisher after submit instead of tripping PUBLISH_UNSUPPORTED_RESPONSE
        # after claiming a lease.
        from gh_address_cr.core import workflow

        class FakeGitHubClient(UnstackedGitHubClient):
            def __init__(self):
                self.replies = []
                self.resolved = []

            def post_reply(self, repo, pr_number, thread_id, body):
                self.replies.append((repo, pr_number, thread_id, body))
                return "https://github.test/reply/single-decline"

            def resolve_thread(self, repo, pr_number, thread_id):
                self.resolved.append((repo, pr_number, thread_id))
                return True

        repo = "owner/repo"
        pr_number = "512"
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"GH_ADDRESS_CR_STATE_DIR": tmp}, clear=False):
                manager = self._write_session(
                    repo, pr_number, github_thread("github-thread:THREAD_SINGLE_PUB")
                )
                client = FakeGitHubClient()

                result = workflow.decline_item(
                    repo,
                    pr_number,
                    item_id="github-thread:THREAD_SINGLE_PUB",
                    agent_id="fixer-1",
                    resolution=resolution,
                    why="Style preference only; not a defect.",
                    publish=True,
                    github_client=client,
                )

                self.assertEqual(result["status"], "DECLINE_COMPLETE")
                self.assertEqual(result["submit"]["publish"]["status"], "PUBLISH_COMPLETE")
                # The nested submit payload must agree with the outer result: it
                # previously kept submit_action_response's "run agent publish" text
                # after the reply had already been posted (PR #274 review).
                self.assertEqual(result["submit"]["next_action"], result["next_action"])
                self.assertNotIn("agent publish", result["submit"]["next_action"])
                self.assertEqual(len(client.replies), 1)
                active = [
                    lease
                    for lease in manager.load().get("leases", {}).values()
                    if lease.get("status") in {"active", "submitted"}
                ]
                self.assertEqual(active, [])

    def test_single_reject_with_publish_posts_reply(self):
        self._assert_single_decline_with_publish("reject")

    def test_single_clarify_with_publish_posts_reply(self):
        self._assert_single_decline_with_publish("clarify")

    def test_single_decline_publish_on_local_finding_rejected_without_lease(self):
        # --publish only covers GitHub review threads; a local finding must be
        # refused before a fixer lease is claimed, not reported as published.
        from gh_address_cr.core import workflow
        from gh_address_cr.core.errors import WorkflowError

        repo = "owner/repo"
        pr_number = "513"
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"GH_ADDRESS_CR_STATE_DIR": tmp}, clear=False):
                manager = self._write_session(repo, pr_number, open_item("local:1"))

                with self.assertRaises(WorkflowError) as ctx:
                    workflow.decline_item(
                        repo,
                        pr_number,
                        item_id="local:1",
                        agent_id="fixer-1",
                        resolution="reject",
                        why="Not applicable to this change.",
                        publish=True,
                        github_client=UnstackedGitHubClient(),
                    )

                self.assertEqual(ctx.exception.reason_code, "PUBLISH_UNSUPPORTED_RESPONSE")
                self.assertEqual(manager.load().get("leases", {}), {})

    def _assert_files_decline_with_publish(self, resolution):
        # #273 follow-up: the files-selection path takes --publish for reject and
        # clarify (it publishes via publisher, not the fix-only submit shortcut).
        from gh_address_cr.core import workflow_matching

        class FakeGitHubClient(UnstackedGitHubClient):
            def __init__(self):
                self.replies = []
                self.resolved = []

            def post_reply(self, repo, pr_number, thread_id, body):
                self.replies.append((repo, pr_number, thread_id, body))
                return "https://github.test/reply/files-decline"

            def resolve_thread(self, repo, pr_number, thread_id):
                self.resolved.append((repo, pr_number, thread_id))
                return True

        repo = "owner/repo"
        pr_number = "511"
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"GH_ADDRESS_CR_STATE_DIR": tmp}, clear=False):
                manager = self._write_session(
                    repo, pr_number, github_thread("github-thread:THREAD_FILES_PUB")
                )
                client = FakeGitHubClient()

                result = workflow_matching.decline_matching_threads(
                    repo,
                    pr_number,
                    agent_id="fixer-1",
                    files=["src/shared.py"],
                    resolution=resolution,
                    homogeneous_reason="Shared style nit; declining with rationale.",
                    publish=True,
                    github_client=client,
                )

                self.assertEqual(result["accepted_count"], 1)
                self.assertEqual(result["publish"]["status"], "PUBLISH_COMPLETE")
                self.assertEqual(len(client.replies), 1)
                active = [
                    lease
                    for lease in manager.load().get("leases", {}).values()
                    if lease.get("status") in {"active", "submitted"}
                ]
                self.assertEqual(active, [])

    def test_files_reject_with_publish_posts_reply(self):
        self._assert_files_decline_with_publish("reject")

    def test_files_clarify_with_publish_posts_reply(self):
        self._assert_files_decline_with_publish("clarify")

    def test_decline_second_agent_hits_lease_locked(self):
        # An item already leased by another agent blocks a second agent's
        # decline_item(...) the same way it blocks fast_fix_item(...) —
        # decline_item composes the same disposition-agnostic
        # issue_action_request lease primitive (FR-009).
        from datetime import datetime, timedelta, timezone

        from gh_address_cr.core import workflow
        from gh_address_cr.core.errors import WorkflowError

        repo = "owner/repo"
        pr_number = "510"
        now = datetime.now(timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"GH_ADDRESS_CR_STATE_DIR": tmp}, clear=False):
                from gh_address_cr.core.session import SessionManager

                manager = SessionManager(repo, pr_number)
                session = manager.create(status="WAITING_FOR_FIX")
                item = github_thread("github-thread:THREAD_LOCK")
                item["active_lease_id"] = "lease-existing"
                session["items"] = {item["item_id"]: item}
                session["leases"] = {
                    "lease-existing": {
                        "lease_id": "lease-existing",
                        "item_id": "github-thread:THREAD_LOCK",
                        "agent_id": "fixer-1",
                        "role": "fixer",
                        "status": "active",
                        "created_at": now.isoformat(),
                        "expires_at": (now + timedelta(hours=1)).isoformat(),
                        "resume_token": "resume:req_existing",
                        "request_hash": "existing-request-hash",
                        "request_id": "req_existing",
                        "conflict_keys": [],
                    }
                }
                manager.save(session)

                with self.assertRaises(WorkflowError) as ctx:
                    workflow.decline_item(
                        repo, pr_number,
                        item_id="github-thread:THREAD_LOCK",
                        agent_id="fixer-2",
                        resolution="reject",
                        why="Style preference only; not a defect.",
                    )
                self.assertEqual(ctx.exception.reason_code, "LEASE_LOCKED_ITEM")


class CrossAxisCompositionCLITest(PythonScriptTestCase):
    def setUp(self):
        super().setUp()
        self.install_fake_pr_commits()

    """T017: the full cross-axis product — every valid cell resolves, every
    same-axis conflict / incoherent-evidence cell yields one directive
    reason code."""

    REASON = "This is a shared style nit, not a defect; declining with rationale."

    def write_session(self, *, items):
        self.workspace_dir().mkdir(parents=True, exist_ok=True)
        payload = {
            "session_id": "session_crossaxis",
            "repo": self.repo,
            "pr_number": self.pr,
            "status": "WAITING_FOR_FIX",
            "items": {item["item_id"]: item for item in items},
            "leases": {},
            "ledger_path": str(self.workspace_dir() / "evidence.jsonl"),
            "metrics": {"blocking_items_count": len(items)},
        }
        self.session_file().write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")

    # --- valid cross-axis cells ---

    def test_files_reject_stale_succeeds_without_match_files(self):
        # (files x reject x stale), no --match-files (F1 regression guard).
        self.write_session(items=[stale_github_thread_item("github-thread:fstale1")])

        result = self.run_runtime_module(
            "agent", "resolve", self.repo, self.pr,
            "--disposition", "reject",
            "--files", "src/example.py",
            "--stale",
            "--why", self.REASON,
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_files_fix_stale_succeeds(self):
        # (files x fix x stale): requires explicit --disposition fix and --why.
        self.write_session(items=[stale_github_thread_item("github-thread:ffixstale")])

        result = self.run_runtime_module(
            "agent", "resolve", self.repo, self.pr,
            "--disposition", "fix",
            "--commit", "abc123",
            "--files", "src/example.py",
            "--stale",
            "--why", "Verified the outdated review thread was addressed in commit abc123.",
            "--validation", "unit-tests=passed@100ms",
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        item = self.load_session()["items"]["github-thread:ffixstale"]
        self.assertEqual(
            item["classification_evidence"]["note"],
            "Verified the outdated review thread was addressed in commit abc123.",
        )

    def test_files_clarify_fresh_succeeds(self):
        # (files x clarify x fresh).
        self.write_session(items=[github_thread("github-thread:fclarify")])

        result = self.run_runtime_module(
            "agent", "resolve", self.repo, self.pr,
            "--disposition", "clarify",
            "--files", "src/shared.py",
            "--why", self.REASON,
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)["status"], "DECLINE_ALL_ACCEPTED")

    def test_files_defer_stale_succeeds(self):
        self.write_session(items=[stale_github_thread_item("github-thread:fdefer")])

        result = self.run_runtime_module(
            "agent", "resolve", self.repo, self.pr,
            "--disposition", "defer",
            "--files", "src/example.py",
            "--stale",
            "--why", self.REASON,
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["status"], "STALE_RESOLUTION_ACCEPTED")
        self.assertEqual(payload["resolution"], "defer")

    def test_single_trivial_stale_succeeds(self):
        # The single-thread trivial fast path also supports a stale thread.
        self.write_session(
            items=[
                stale_github_thread_item("github-thread:trivialstale")
                | {"body": "Fix typo: 'recieve' should be 'receive'.", "title": "Typo in docstring"}
            ]
        )

        result = self.run_runtime_module(
            "agent", "resolve", self.repo, self.pr,
            "github-thread:trivialstale",
            "--disposition", "trivial",
            "--stale",
            "--commit", "abc123",
            "--files", "src/example.py",
            "--summary", "Fixed a typo.",
            "--why", "Docs-only correction.",
            "--validation", "spellcheck=passed@50ms",
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_batch_dispatch_routes_to_batch_primitive(self):
        # (batch x mixed): batch dispatch is orthogonal to the disposition
        # axis (each item's resolution lives inside the batch payload, not
        # behind --disposition) and is untouched by this feature; assert
        # only that selection routing still reaches the batch primitive.
        from unittest.mock import patch as mock_patch

        with mock_patch(
            "gh_address_cr.commands.agent.workflow.fast_fix_from_batch_input",
            return_value={"status": "FAST_FIX_ALL_COMPLETE"},
        ) as mocked:
            result = self.run_runtime_module(
                "agent", "resolve", self.repo, self.pr,
                "--input", "batch-response.json",
            )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        mocked.assert_called_once()

    # --- same-axis conflicts / incoherent evidence ---

    def test_item_id_and_files_selection_conflict_for_decline(self):
        self.write_session(items=[github_thread("github-thread:selconflict")])

        result = self.run_runtime_module(
            "agent", "resolve", self.repo, self.pr,
            "github-thread:selconflict",
            "--disposition", "reject",
            "--files", "src/shared.py",
            "--why", self.REASON,
        )

        self.assertEqual(result.returncode, 2)
        self.assertEqual(json.loads(result.stdout)["reason_code"], "RESOLVE_AXIS_CONFLICT")

    def test_fix_evidence_with_decline_disposition_is_incoherent(self):
        self.write_session(items=[github_thread("github-thread:incoherent")])

        result = self.run_runtime_module(
            "agent", "resolve", self.repo, self.pr,
            "github-thread:incoherent",
            "--disposition", "clarify",
            "--commit", "abc123",
            "--why", self.REASON,
        )

        self.assertEqual(result.returncode, 2)
        self.assertEqual(json.loads(result.stdout)["reason_code"], "RESOLVE_EVIDENCE_INCOHERENT")

    def test_batch_defer_is_incoherent(self):
        result = self.run_runtime_module(
            "agent", "resolve", self.repo, self.pr,
            "--input", "batch-response.json",
            "--disposition", "defer",
            "--why", self.REASON,
        )

        self.assertEqual(result.returncode, 2)
        self.assertEqual(json.loads(result.stdout)["reason_code"], "RESOLVE_EVIDENCE_INCOHERENT")

    def test_batch_explicit_fix_disposition_is_incoherent(self):
        result = self.run_runtime_module(
            "agent", "resolve", self.repo, self.pr,
            "--input", "batch-response.json",
            "--disposition", "fix",
        )

        self.assertEqual(result.returncode, 2)
        self.assertEqual(json.loads(result.stdout)["reason_code"], "RESOLVE_EVIDENCE_INCOHERENT")

    def test_trivial_with_files_and_no_item_id_requires_item_id(self):
        # (F2): the one retained, intentional cross-axis exclusion.
        self.write_session(items=[github_thread("github-thread:trivialnoitem")])

        result = self.run_runtime_module(
            "agent", "resolve", self.repo, self.pr,
            "--disposition", "trivial",
            "--files", "src/shared.py",
            "--commit", "abc123",
            "--summary", "Fixed a typo.",
            "--why", "Docs-only correction.",
        )

        self.assertEqual(result.returncode, 2)
        self.assertEqual(json.loads(result.stdout)["reason_code"], "TRIVIAL_REQUIRES_ITEM_ID")


class FixEvidenceMissingArgsUnchangedTest(PythonScriptTestCase):
    """T018: fix-disposition missing-evidence codes are preserved, not renamed."""

    def write_session(self, *, items):
        self.workspace_dir().mkdir(parents=True, exist_ok=True)
        payload = {
            "session_id": "session_missingargs",
            "repo": self.repo,
            "pr_number": self.pr,
            "status": "WAITING_FOR_FIX",
            "items": {item["item_id"]: item for item in items},
            "leases": {},
            "ledger_path": str(self.workspace_dir() / "evidence.jsonl"),
            "metrics": {"blocking_items_count": len(items)},
        }
        self.session_file().write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")

    def test_single_fix_missing_evidence_is_missing_resolve_args(self):
        self.write_session(items=[github_thread("github-thread:missingsingle")])

        result = self.run_runtime_module(
            "agent", "resolve", self.repo, self.pr,
            "github-thread:missingsingle",
            "--disposition", "fix",
        )

        self.assertEqual(result.returncode, 2)
        self.assertEqual(json.loads(result.stdout)["reason_code"], "MISSING_RESOLVE_ARGS")

    def test_single_fix_whitespace_why_is_missing_resolve_args(self):
        self.write_session(items=[github_thread("github-thread:blankwhy")])

        result = self.run_runtime_module(
            "agent", "resolve", self.repo, self.pr,
            "github-thread:blankwhy",
            "--disposition", "fix",
            "--commit", "abc123",
            "--files", "src/shared.py",
            "--summary", "Fixed issue.",
            "--why", "   ",
            "--validation", "unit-tests=passed@50ms",
        )

        self.assertEqual(result.returncode, 2)
        self.assertEqual(json.loads(result.stdout)["reason_code"], "MISSING_RESOLVE_ARGS")

    def test_collective_fix_missing_commit_is_missing_fix_reply_commit_hash(self):
        self.write_session(items=[github_thread("github-thread:missingcollective")])

        result = self.run_runtime_module("agent", "resolve", self.repo, self.pr, "--disposition", "fix")

        self.assertEqual(result.returncode, 2)
        self.assertEqual(json.loads(result.stdout)["reason_code"], "MISSING_FIX_REPLY_COMMIT_HASH")

    def test_stale_fix_missing_or_blank_why_is_rejected(self):
        self.write_session(items=[stale_github_thread_item("github-thread:stalewhy")])
        for extra in ([], ["--why", "   "]):
            with self.subTest(extra=extra):
                result = self.run_runtime_module(
                    "agent", "resolve", self.repo, self.pr,
                    "--disposition", "fix",
                    "--commit", "abc123",
                    "--files", "src/example.py",
                    "--stale",
                    "--validation", "unit-tests=passed@100ms",
                    *extra,
                )
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                payload = json.loads(result.stdout)
                self.assertEqual(payload["reason_code"], "MISSING_RESOLVE_ARGS")
                self.assertEqual(payload["waiting_on"], "stale_resolution_input")

    def test_omitting_disposition_fails_fast_across_all_non_input_forms(self):
        self.write_session(items=[github_thread("github-thread:nodisp")])
        cases = (
            ("bare", []),
            ("single_item", ["github-thread:nodisp", "--commit", "abc123", "--files", "src/shared.py", "--summary", "s", "--why", "w", "--validation", "t=passed"]),
            ("files_fix", ["--commit", "abc123", "--files", "src/shared.py", "--why", "w", "--validation", "t=passed"]),
            ("stale_fix", ["--commit", "abc123", "--files", "src/shared.py", "--why", "w", "--validation", "t=passed", "--stale"]),
            ("closed_fix", ["github-thread:nodisp", "--closed", "--commit", "abc123", "--files", "src/shared.py", "--summary", "s", "--why", "w", "--validation", "t=passed"]),
        )
        for label, extra in cases:
            with self.subTest(case=label):
                result = self.run_runtime_module("agent", "resolve", self.repo, self.pr, *extra)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                payload = json.loads(result.stdout)
                self.assertEqual(payload["reason_code"], "MISSING_DISPOSITION")
                self.assertEqual(payload["waiting_on"], "resolve_axis")
                self.assertIn("--disposition", payload["remediation"]["summary"])
        from gh_address_cr.core.session import load_session

        session = load_session(self.repo, self.pr)
        self.assertEqual(session["leases"], {})
        self.assertNotIn("classification_evidence", session["items"]["github-thread:nodisp"])


class ResolveHelpDiscoverabilityTest(unittest.TestCase):
    """T019: --help documents the three axes, not a list of mode-preset flags."""

    def test_help_documents_axis_parameters(self):
        import io
        from contextlib import redirect_stdout

        from gh_address_cr.commands.agent import handle_agent_resolve

        buf = io.StringIO()
        with redirect_stdout(buf), self.assertRaises(SystemExit):
            handle_agent_resolve(None, ["o/r", "1", "--help"])
        help_text = buf.getvalue()

        for token in ("--disposition", "--stale", "--files", "--input", "item_id"):
            self.assertIn(token, help_text)

        self.assertIn("defer", help_text)

        # PR #206 CR: --why's help text must not read as reject/clarify-only —
        # it is also the shared rationale for a homogeneous fix (files selection).
        options_section = help_text[help_text.index("--why", help_text.index("options:")):]
        why_description = options_section.split("--agent-id")[0]
        self.assertIn("homogeneous", why_description.lower())


if __name__ == "__main__":
    unittest.main()

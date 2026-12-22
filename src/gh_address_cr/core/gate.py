"""Final-gate aggregation for PR-scoped review sessions."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping

from gh_address_cr.core import command_templates, protocol_codes
from gh_address_cr.core.github_thread_state import (
    GITHUB_THREAD_TERMINAL_STATES,
    is_stale_or_outdated_github_thread,
)
from gh_address_cr.core.logic_validation import generate_logic_validation_signals
from gh_address_cr.core.parallel_reads import gather_reads
from gh_address_cr.core.runtime_kernel.final_gate import (
    COUNT_KEYS,
    DISPOSITION_KEYS,
    FAILURE_ORDER,
    FINAL_GATE_BLOCKING_GITHUB_ITEMS,
    FINAL_GATE_BLOCKING_LOCAL_ITEMS,
    FINAL_GATE_LOGIC_VALIDATION_BLOCKING,
    FINAL_GATE_MISSING_REPLY_EVIDENCE,
    FINAL_GATE_MISSING_VALIDATION_EVIDENCE,
    FINAL_GATE_PENDING_CURRENT_LOGIN_REVIEW,
    FINAL_GATE_PR_CHECKS_NOT_GREEN,
    FINAL_GATE_REQUIRED_CHECKS_MISSING,
    FINAL_GATE_UNRESOLVED_REMOTE_THREADS,
    build_final_gate_facts,
    evaluate_final_gate_policy,
    has_content,
    project_final_gate,
    thread_identifier,
    thread_is_resolved,
)
from gh_address_cr.core.runtime_kernel.stack import unavailable_stack_context
from gh_address_cr.core.session import SessionError, SessionManager, cached_stack_context
from gh_address_cr.core.severity import (
    apply_severity_evidence,
    extract_review_priority_evidence,
    extract_severity_evidence,
    first_scene_item_severity,
    review_priority_evidence,
    severity_evidence,
)
from gh_address_cr.github.client import GitHubClient
from gh_address_cr.github.errors import GitHubNoChecksError

PASS_EXIT_CODE = 0
FAIL_EXIT_CODE = 5

GITHUB_TERMINAL_STATES = GITHUB_THREAD_TERMINAL_STATES

CHECKS_NOT_EVALUATED_ADVISORY = (
    "PR checks were not evaluated (--require-checks / --require-required-checks omitted); "
    "asynchronous CI checks or review bots may still be running on the latest push."
)


@dataclass(frozen=True)
class GateResult:
    repo: str
    pr_number: str
    counts: dict[str, int]
    failure_codes: list[str]
    check_requirement: str | None = None
    logic_validation_signals: list[dict[str, Any]] | None = None
    reply_evidence_blockers: list[dict[str, Any]] | None = None
    historical_reply_items: list[dict[str, Any]] | None = None
    stack_context: dict[str, Any] | None = None
    disposition_counts: dict[str, int] | None = None

    def resolved_disposition_counts(self) -> dict[str, int]:
        raw = self.disposition_counts or {}
        return {key: int(raw.get(key, 0)) for key in DISPOSITION_KEYS}

    def advisory_notes(self) -> list[str]:
        if self.check_requirement is None:
            return [CHECKS_NOT_EVALUATED_ADVISORY]
        return []

    @property
    def passed(self) -> bool:
        return not self.failure_codes

    @property
    def reason_code(self) -> str | None:
        return self.failure_codes[0] if self.failure_codes else None

    @property
    def waiting_on(self) -> str | None:
        if not self.reason_code:
            return None
        for code, _, waiting_on in FAILURE_ORDER:
            if code == self.reason_code:
                return waiting_on
        if self.reason_code in {
            "FINAL_GATE_STALE_REVISION_EVIDENCE",
            "FINAL_GATE_UNBOUND_REVISION_EVIDENCE",
        }:
            return "validation_evidence"
        return "final_gate"

    @property
    def exit_code(self) -> int:
        return PASS_EXIT_CODE if self.passed else FAIL_EXIT_CODE

    def to_machine_summary(self) -> dict[str, Any]:
        stack_availability = str((self.stack_context or {}).get("availability") or "")
        return {
            "status": "PASSED" if self.passed else "FAILED",
            "repo": self.repo,
            "pr_number": self.pr_number,
            "item_id": None,
            "item_kind": None,
            "counts": dict(self.counts),
            "artifact_path": None,
            "reason_code": self.reason_code,
            "waiting_on": self.waiting_on,
            "next_action": _next_action(
                self.reason_code,
                repo=self.repo,
                pr_number=self.pr_number,
                passed=self.passed,
                logic_validation_signals=self.logic_validation_signals,
                reply_evidence_blockers=self.reply_evidence_blockers,
            ),
            "exit_code": self.exit_code,
            # Authoritative completion proof (pending reviews + checks evaluated),
            # distinct from the inline pre-gate emitted by review/address/threads.
            "gate_scope": "final",
            "completion_scope": "pull_request",
            "stack_context": dict(self.stack_context or {}),
            "stack_merge_readiness": (
                "unknown" if stack_availability in {"unavailable", "invalid"} else "not_evaluated"
            ),
            "failure_codes": list(self.failure_codes),
            "check_requirement": self.check_requirement,
            "commands": _final_gate_commands(self.repo, self.pr_number),
            "logic_validation_signals": list(self.logic_validation_signals or []),
            "reply_evidence_blockers": list(self.reply_evidence_blockers or []),
            "historical_reply_items": list(self.historical_reply_items or []),
            "disposition_counts": self.resolved_disposition_counts(),
            "advisory_notes": self.advisory_notes(),
        }


class Gatekeeper:
    def __init__(self, *, github_client: Any | None = None):
        self.github_client = github_client or GitHubClient()

    def run(
        self,
        repo: str,
        pr_number: str,
        *,
        snapshot_path: str | Path | None = None,
        require_checks: bool = False,
        require_required_checks: bool = False,
        observed_stack_context: Any | None = None,
        require_existing_session: bool = False,
    ) -> GateResult:
        manager = SessionManager(repo, str(pr_number))
        try:
            session = manager.load()
        except SessionError as exc:
            # Only a missing session is replaced; a busy, stale, or invalid store
            # keeps its own reason code instead of being masked by a fresh session.
            if require_existing_session or exc.reason_code != "SESSION_NOT_FOUND":
                raise
            session = manager.create(status="WAITING_FOR_GATE")
        # Independent reads are issued together; outcomes are consumed in the original
        # sequential order so the first failing read still decides which error surfaces.
        # Wave 1: the viewer login and stack facts do not depend on each other.
        # Wave 2: threads, pending reviews, and checks only need the login from wave 1.
        def read_stack() -> Any:
            get_stack_context = getattr(self.github_client, "get_stack_context", None)
            if not callable(get_stack_context):
                return None
            try:
                return get_stack_context(repo, str(pr_number))
            except Exception:
                return unavailable_stack_context(repo, str(pr_number))

        if observed_stack_context is not None:
            # The stack facts are already in hand, so there is nothing to overlap with.
            observed_stack = observed_stack_context
            current_login = self.github_client.viewer_login()
        else:
            stack_outcome, login_outcome = gather_reads(read_stack, self.github_client.viewer_login)
            observed_stack = stack_outcome.unwrap()
            current_login = login_outcome.unwrap()
        if observed_stack is not None:
            try:
                serialized_stack = observed_stack.to_dict()
            except (AttributeError, TypeError, ValueError):
                serialized_stack = None
            if serialized_stack is not None:
                from gh_address_cr.core.session import cache_pull_request_context

                cache_pull_request_context(session, serialized_stack)

        def read_checks() -> list[dict[str, Any]]:
            try:
                return self.github_client.list_pr_checks(repo, str(pr_number), required=require_required_checks)
            except GitHubNoChecksError:
                # No (required) check runs: evaluated as FINAL_GATE_REQUIRED_CHECKS_MISSING.
                return []

        threads_outcome, pending_outcome, checks_outcome = gather_reads(
            (lambda: _load_thread_snapshot(snapshot_path))
            if snapshot_path
            else (lambda: self.github_client.list_threads(repo, str(pr_number))),
            lambda: self.github_client.list_pending_reviews(repo, str(pr_number), current_login),
            read_checks if (require_checks or require_required_checks) else (lambda: []),
        )
        remote_threads = threads_outcome.unwrap()
        pending_reviews = pending_outcome.unwrap()
        check_runs: list[dict[str, Any]] = checks_outcome.unwrap()
        previous_item_ids = set(map(str, session.get("items") or {}))
        merged_session = _session_with_remote_threads(session, remote_threads, current_login=current_login)
        from gh_address_cr.evidence.ledger import record_new_item_observations

        record_new_item_observations(merged_session, previous_item_ids)
        result = evaluate_final_gate(
            merged_session,
            remote_threads=remote_threads,
            pending_reviews=pending_reviews,
            current_login=current_login,
            check_runs=check_runs,
            check_requirement="required" if require_required_checks else ("all" if require_checks else None),
        )
        metrics = dict(merged_session.get("metrics") or {})
        metrics.update(
            {
                "blocking_items_count": result.counts["blocking_items_count"],
                "unresolved_github_threads_count": result.counts["unresolved_github_threads_count"],
                "github_threads_missing_reply_count": result.counts["github_threads_missing_reply_count"],
                "pending_current_login_review_count": result.counts["pending_current_login_review_count"],
                "pr_checks_failed_count": result.counts["pr_checks_failed_count"],
                "pr_checks_pending_count": result.counts["pr_checks_pending_count"],
            }
        )
        merged_session["metrics"] = metrics
        manager.save(merged_session)
        return result


def evaluate_final_gate(
    session: Mapping[str, Any],
    *,
    remote_threads: Iterable[Mapping[str, Any]] = (),
    pending_reviews: Iterable[Mapping[str, Any]] = (),
    current_login: str | None = None,
    check_runs: Iterable[Mapping[str, Any]] = (),
    check_requirement: str | None = None,
) -> GateResult:
    logic_validation_signals = [signal.to_dict() for signal in generate_logic_validation_signals(session)]
    facts = build_final_gate_facts(
        session,
        remote_threads=remote_threads,
        pending_reviews=pending_reviews,
        current_login=current_login,
        check_runs=check_runs,
        check_requirement=check_requirement,
        logic_validation_signals=logic_validation_signals,
    )
    projection = project_final_gate(
        facts,
        current_login=current_login,
        check_requirement=check_requirement,
    )
    decision = evaluate_final_gate_policy(projection)

    return GateResult(
        repo=str(session.get("repo") or ""),
        pr_number=str(session.get("pr_number") or ""),
        counts={key: projection.counts[key] for key in COUNT_KEYS},
        failure_codes=list(decision.failure_codes),
        check_requirement=check_requirement,
        logic_validation_signals=logic_validation_signals,
        reply_evidence_blockers=list(projection.missing_reply_items),
        historical_reply_items=list(projection.historical_reply_items),
        stack_context=cached_stack_context(dict(session)),
        disposition_counts=dict(projection.disposition_counts),
    )


def _load_thread_snapshot(snapshot_path: str | Path | None) -> list[dict[str, Any]]:
    if not snapshot_path:
        return []
    path = Path(snapshot_path)
    if not path.exists():
        raise FileNotFoundError(f"Snapshot file not found: {path}")
    raw = path.read_text(encoding="utf-8").strip()
    if not raw:
        return []
    if raw.startswith("["):
        payload = json.loads(raw)
        if not isinstance(payload, list):
            raise ValueError(f"Snapshot file must contain a JSON array or JSONL rows: {path}")
        return [row for row in payload if isinstance(row, dict)]
    rows: list[dict[str, Any]] = []
    for line_number, line in enumerate(raw.splitlines(), start=1):
        if not line.strip():
            continue
        row = json.loads(line)
        if not isinstance(row, dict):
            raise ValueError(f"Snapshot row {line_number} must be a JSON object: {path}")
        rows.append(row)
    return rows


def session_with_remote_threads(
    session: Mapping[str, Any],
    remote_threads: Iterable[Mapping[str, Any]],
    *,
    current_login: str | None = None,
) -> dict[str, Any]:
    return _session_with_remote_threads(session, remote_threads, current_login=current_login)


def _extract_thread_severity_and_priority(
    thread: Mapping[str, Any],
    item: dict[str, Any],
    first_body: Any,
    first_url: Any,
) -> None:
    raw_severity = thread.get("severity")
    detected_severity = severity_evidence(
        raw_severity,
        source="github_payload",
        raw_marker=str(raw_severity).strip() if raw_severity is not None else None,
        observed_from=thread.get("url") or first_url,
    )
    if detected_severity is None and first_body is not None:
        detected_severity = extract_severity_evidence(
            first_body,
            source="github_first_comment",
            observed_from=first_url,
        )
    if detected_severity:
        apply_severity_evidence(item, detected_severity)
    elif first_scene_item_severity(item):
        item["severity"] = first_scene_item_severity(item)
    else:
        apply_severity_evidence(item, None)

    priority_evidence = review_priority_evidence(
        thread.get("review_priority") or thread.get("priority"),
        source="github_payload",
        raw_marker=str(thread.get("review_priority") or thread.get("priority") or "").strip() or None,
        observed_from=thread.get("url") or first_url,
    )
    if priority_evidence is None and first_body is not None:
        priority_evidence = extract_review_priority_evidence(
            first_body, source="github_first_comment", observed_from=first_url
        )
    if priority_evidence:
        item["review_priority_evidence"] = priority_evidence
    elif first_body is not None:
        item.pop("review_priority_evidence", None)


def _determine_merged_thread_state(thread: Mapping[str, Any], item: dict[str, Any]) -> None:
    is_resolved = thread_is_resolved(thread)
    is_outdated = is_stale_or_outdated_github_thread(thread)
    item["is_outdated"] = is_outdated
    if is_resolved:
        item["state"] = (
            item.get("state") if str(item.get("state") or "").lower() in GITHUB_TERMINAL_STATES else "closed"
        )
        item["status"] = "CLOSED"
        item["blocking"] = False
        item["handled"] = True
    elif _has_publish_ready_evidence(item):
        item["state"] = "publish_ready"
        item["status"] = item.get("status") or "OPEN"
        item["blocking"] = True
    elif is_outdated:
        item["state"] = "stale"
        item["status"] = "STALE"
        item["blocking"] = True
    else:
        item["state"] = "open"
        item["status"] = "OPEN"
        item["blocking"] = True


def _apply_viewer_reply_evidence(
    thread: Mapping[str, Any], item: dict[str, Any], current_login: str | None
) -> None:
    if thread.get("viewer_replied") and thread.get("viewer_reply_url"):
        item["reply_evidence"] = {
            "reply_url": thread["viewer_reply_url"],
            "author_login": thread.get("viewer_login") or item.get("reply_author_login") or current_login,
        }
        item["reply_url"] = thread["viewer_reply_url"]
        item["reply_posted"] = True


def _merge_single_remote_thread(
    thread: Mapping[str, Any],
    thread_id: str,
    existing_item: Mapping[str, Any] | None,
    current_login: str | None = None,
) -> dict[str, Any]:
    item_id = f"github-thread:{thread_id}"
    item = dict(existing_item) if isinstance(existing_item, Mapping) else {}
    item.setdefault("item_id", item_id)
    item.setdefault("item_kind", "github_thread")
    item.setdefault("source", "github")
    item["thread_id"] = thread_id
    item["origin_ref"] = thread_id
    item["path"] = thread.get("path") or item.get("path")
    item["line"] = thread.get("line") or item.get("line")
    item["url"] = thread.get("url") or item.get("url")
    item["body"] = thread.get("body") or item.get("body")
    if thread.get("first_author_login"):
        item["first_author_login"] = thread.get("first_author_login")
    if thread.get("latest_author_login"):
        item["latest_author_login"] = thread.get("latest_author_login")

    first_body = thread.get("first_body")
    if first_body is None and thread.get("comment_source") == "first":
        first_body = thread.get("body")
    first_url = thread.get("first_url") or thread.get("url")

    _extract_thread_severity_and_priority(thread, item, first_body, first_url)
    _determine_merged_thread_state(thread, item)
    _apply_viewer_reply_evidence(thread, item, current_login)
    return item


def _session_with_remote_threads(
    session: Mapping[str, Any],
    remote_threads: Iterable[Mapping[str, Any]],
    *,
    current_login: str | None = None,
) -> dict[str, Any]:
    merged: dict[str, Any] = dict(session)
    raw_items = session.get("items") or {}
    items = dict(raw_items) if isinstance(raw_items, Mapping) else {}
    for thread in remote_threads:
        thread_id = thread_identifier(thread)
        if not thread_id:
            continue
        item_id = f"github-thread:{thread_id}"
        existing = items.get(item_id)
        item = _merge_single_remote_thread(
            thread,
            thread_id,
            existing,
            current_login=current_login,
        )
        items[item_id] = item
    merged["items"] = items
    return merged


def _has_publish_ready_evidence(item: Mapping[str, Any]) -> bool:
    if isinstance(item.get("accepted_response"), Mapping):
        return True
    return has_content(item.get("publish_resolution"))


def _final_gate_commands(repo: str, pr_number: str) -> dict[str, str]:
    if not repo or not pr_number:
        return {}
    return {
        "address": command_templates.address(repo, pr_number),
        "publish": command_templates.publish(repo, pr_number),
        "final_gate": command_templates.final_gate(repo, pr_number),
        "batch_next": command_templates.batch_next(repo, pr_number),
        "resolve_fix": command_templates.resolve_single(repo, pr_number),
        "resolve_decline_item": command_templates.resolve_item_decline(repo, pr_number),
        "resolve_batch": command_templates.resolve_batch(repo, pr_number),
        "resolve_homogeneous": command_templates.resolve_homogeneous(repo, pr_number),
        "resolve_decline": command_templates.resolve_decline(repo, pr_number),
        "resolve_stale": command_templates.resolve_stale(repo, pr_number),
        "evidence_add_reply": command_templates.evidence_add_reply(repo, pr_number),
        "evidence_add_validation": command_templates.evidence_add_validation(repo, pr_number),
    }


def _logic_validation_next_action(
    repo: str,
    pr_number: str,
    logic_validation_signals: list[dict[str, Any]] | None,
) -> str | None:
    if not logic_validation_signals:
        return None
    blocking = [
        signal
        for signal in logic_validation_signals
        if signal.get("gate_effect") == "blocking"
        and signal.get("signal_type") == "missing_required_evidence"
    ]
    if not blocking:
        return None
    item_ids = [str(signal.get("item_id") or "").strip() for signal in blocking]
    if any(not item_id for item_id in item_ids):
        return None
    reconcile_commands = [
        f"`{command_templates.evidence_add_validation(repo, pr_number, item_id=item_id)}`"
        for item_id in item_ids
    ]
    final_gate = command_templates.final_gate(repo, pr_number)
    return (
        f"Record terminal-item validation evidence with {', '.join(reconcile_commands)}, "
        f"then rerun `{final_gate}`."
    )


def _revision_validation_next_action(
    repo: str,
    pr_number: str,
    logic_validation_signals: list[dict[str, Any]] | None,
) -> str:
    signal = next(
        (
            row
            for row in (logic_validation_signals or [])
            if row.get("signal_type") in {"stale_revision_evidence", "unbound_revision_evidence"}
            and row.get("gate_effect") == "blocking"
        ),
        {},
    )
    item_id = str(signal.get("item_id") or "<item_id>")
    reconcile = command_templates.evidence_add_validation(repo, pr_number, item_id=item_id)
    final_gate = command_templates.final_gate(repo, pr_number)
    return f"Record fresh revision-bound validation with `{reconcile}`, then rerun `{final_gate}`."


def _next_action_with_pr(
    reason_code: str,
    repo: str,
    pr_number: str,
    *,
    logic_validation_signals: list[dict[str, Any]] | None = None,
    reply_evidence_blockers: list[dict[str, Any]] | None = None,
) -> str | None:
    final_gate = f"`gh-address-cr final-gate {repo} {pr_number}`"
    if reason_code == FINAL_GATE_UNRESOLVED_REMOTE_THREADS:
        return f"Run `gh-address-cr address {repo} {pr_number} --lean`, publish accepted evidence, then rerun {final_gate}."
    if reason_code == FINAL_GATE_MISSING_REPLY_EVIDENCE:
        reconcile_blocker = next(
            (
                blocker
                for blocker in (reply_evidence_blockers or [])
                if blocker.get("recoverability") == "reconcile"
            ),
            None,
        )
        if reconcile_blocker is not None:
            item_id = str(reconcile_blocker.get("item_id") or "<item_id>")
            reply = command_templates.resolve_closed_fix(repo, pr_number, item_id)
            explain = command_templates.resolve_closed_clarify(repo, pr_number, item_id)
            reconcile = command_templates.evidence_add_reply(repo, pr_number, item_id=item_id)
            return (
                f"The thread was resolved without a reply from this session. Let the runtime reply: `{reply}` "
                f"after a code fix, or `{explain}` when no change was needed. If you already replied, record it "
                f"with `{reconcile}`. Then rerun {final_gate}."
            )
        return f"Run `gh-address-cr agent publish {repo} {pr_number}`, then rerun {final_gate}."
    if reason_code == FINAL_GATE_PENDING_CURRENT_LOGIN_REVIEW:
        return f"Submit or dismiss pending reviews for the current GitHub login, then rerun {final_gate}."
    if reason_code == FINAL_GATE_BLOCKING_GITHUB_ITEMS:
        return f"Run `gh-address-cr agent publish {repo} {pr_number}` or `gh-address-cr address {repo} {pr_number} --lean`, then rerun {final_gate}."
    if reason_code == FINAL_GATE_BLOCKING_LOCAL_ITEMS:
        return f"Run `gh-address-cr review {repo} {pr_number}` or close/defer local items, then rerun {final_gate}."
    if reason_code == FINAL_GATE_MISSING_VALIDATION_EVIDENCE:
        targeted = _logic_validation_next_action(repo, pr_number, logic_validation_signals)
        if targeted is not None:
            return targeted
        return f"Run `gh-address-cr agent evidence add {repo} {pr_number} ...`, then rerun {final_gate}."
    if reason_code in {
        protocol_codes.FINAL_GATE_STALE_REVISION_EVIDENCE,
        protocol_codes.FINAL_GATE_UNBOUND_REVISION_EVIDENCE,
    }:
        return _revision_validation_next_action(repo, pr_number, logic_validation_signals)
    if reason_code == FINAL_GATE_PR_CHECKS_NOT_GREEN:
        return f"Wait for PR checks to pass or fix failing checks, then rerun {final_gate}."
    if reason_code == FINAL_GATE_REQUIRED_CHECKS_MISSING:
        return (
            "This PR has no check runs (or its base branch requires none), so `--require-checks` / "
            "`--require-required-checks` cannot be satisfied. Configure CI or required status checks, "
            f"or rerun {final_gate} without that flag."
        )
    if reason_code == FINAL_GATE_LOGIC_VALIDATION_BLOCKING:
        return _logic_validation_next_action(repo, pr_number, logic_validation_signals)
    return None


def _next_action_generic(reason_code: str) -> str:
    if reason_code == FINAL_GATE_UNRESOLVED_REMOTE_THREADS:
        return "Resolve all remote GitHub review threads, then rerun final-gate."
    if reason_code == FINAL_GATE_MISSING_REPLY_EVIDENCE:
        return "Record durable reply evidence for terminal GitHub threads, then rerun final-gate."
    if reason_code == FINAL_GATE_PENDING_CURRENT_LOGIN_REVIEW:
        return "Submit or dismiss pending reviews for the current GitHub login, then rerun final-gate."
    if reason_code == FINAL_GATE_BLOCKING_GITHUB_ITEMS:
        return "Publish or resolve blocking GitHub review-thread items, then rerun final-gate."
    if reason_code == FINAL_GATE_BLOCKING_LOCAL_ITEMS:
        return "Close or explicitly defer blocking local items, then rerun final-gate."
    if reason_code == FINAL_GATE_MISSING_VALIDATION_EVIDENCE:
        return "Record validation evidence for terminal local findings, then rerun final-gate."
    if reason_code == FINAL_GATE_PR_CHECKS_NOT_GREEN:
        return "Wait for PR checks to pass or fix failing checks, then rerun final-gate."
    if reason_code == FINAL_GATE_REQUIRED_CHECKS_MISSING:
        return "Configure CI or required status checks, or rerun final-gate without the checks requirement."
    if reason_code == FINAL_GATE_LOGIC_VALIDATION_BLOCKING:
        return "Inspect final-gate diagnostics, fix blockers, then rerun final-gate."
    return "Inspect final-gate diagnostics, fix blockers, then rerun final-gate."


def _next_action(
    reason_code: str | None,
    *,
    repo: str = "",
    pr_number: str = "",
    passed: bool = False,
    logic_validation_signals: list[dict[str, Any]] | None = None,
    reply_evidence_blockers: list[dict[str, Any]] | None = None,
) -> str:
    if reason_code is None:
        if passed:
            return "Completion may be claimed."
        return "Status unknown: pending check results."
    if repo and pr_number:
        result = _next_action_with_pr(
            reason_code,
            repo,
            pr_number,
            logic_validation_signals=logic_validation_signals,
            reply_evidence_blockers=reply_evidence_blockers,
        )
        if result is not None:
            return result
    return _next_action_generic(reason_code)

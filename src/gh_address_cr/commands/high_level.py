"""High-level review command runtime service."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from collections.abc import Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator
from uuid import uuid4

from gh_address_cr import PROTOCOL_VERSION
from gh_address_cr.commands.common import write_json_summary
from gh_address_cr.core import command_templates
from gh_address_cr.core import gate as core_gate
from gh_address_cr.core import session as session_store
from gh_address_cr.core.github_thread_state import (
    is_claimable_github_thread,
    is_resolved_github_thread,
    is_stale_or_outdated_github_thread,
)
from gh_address_cr.core.handoff import (
    ensure_handoff_state as _ensure_handoff_state,
)
from gh_address_cr.core.handoff import (
    record_producer_result,
)
from gh_address_cr.core.io import write_json_atomic
from gh_address_cr.core.parallel_reads import gather_reads
from gh_address_cr.core.primary_action import (
    build_recommendation_observation,
    project_context_summary,
    project_primary_action,
)
from gh_address_cr.core.runtime_kernel.stack import unavailable_stack_context
from gh_address_cr.core.severity import apply_severity_evidence, severity_evidence
from gh_address_cr.core.telemetry_runtime import note_command_reason_code
from gh_address_cr.core.untrusted_content import request_item_projection
from gh_address_cr.github.client import GitHubClient
from gh_address_cr.github.diagnostics import github_waiting_on
from gh_address_cr.github.errors import GitHubError, GitHubNoChecksError
from gh_address_cr.intake.findings import (
    EMPTY_FINDINGS_INPUT_MESSAGE,
    FindingsFormatError,
    normalize_findings_payload,
    with_local_item_fields,
)

ADAPTER_TIMEOUT_SECONDS = 300.0


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _workspace_root(repo: str, pr_number: str) -> Path:
    return session_store.workspace_dir(repo, pr_number)


def _default_artifact_path(repo: str, pr_number: str) -> str | None:
    """The workspace path for a summary, or None when the target is too malformed to name one."""
    workspace = session_store.workspace_path_if_valid(repo, pr_number)
    return str(workspace) if workspace is not None else None


def _persist_machine_summary(repo: str, pr_number: str, payload: dict[str, Any]) -> None:
    path = _workspace_root(repo, pr_number) / "last-machine-summary.json"
    write_json_atomic(path, payload)


def _build_preflight_summary(
    command: str,
    repo: str,
    pr_number: str,
    *,
    status: str = "FAILED",
    exit_code: int,
    reason_code: str,
    waiting_on: str | None,
    next_action: str,
    artifact_path: str | None = None,
    diagnostics: dict[str, Any] | None = None,
) -> dict[str, Any]:
    summary = {
        "status": status,
        "repo": repo,
        "pr_number": pr_number,
        "item_id": None,
        "item_kind": None,
        "counts": {
            "blocking_items_count": None,
            "open_local_findings_count": None,
            "unresolved_github_threads_count": None,
            "needs_human_items_count": None,
        },
        "artifact_path": artifact_path or str(session_store.workspace_dir(repo, pr_number)),
        "reason_code": reason_code,
        "waiting_on": waiting_on,
        "next_action": next_action,
        "exit_code": exit_code,
        "gate_scope": "inline",
        "commands": summary_commands(repo, pr_number),
    }
    summary["primary_action"] = project_primary_action(
        repo=repo,
        pr_number=pr_number,
        command=command,
        status=status,
        reason_code=reason_code,
        waiting_on=waiting_on,
        session={},
    )
    if diagnostics:
        summary["diagnostics"] = diagnostics
    return summary


def _load_or_create_session(repo: str, pr_number: str) -> dict[str, Any]:
    manager = session_store.SessionManager(repo, str(pr_number))
    created = False
    try:
        session = manager.load()
    except session_store.SessionError as exc:
        if exc.reason_code != "SESSION_NOT_FOUND":
            raise
        session = manager.create(status="ACTIVE")
        created = True
    _ensure_native_session_fields(session)
    if created:
        from gh_address_cr.core.telemetry import configure_context_safely

        configure_context_safely(repo, pr_number)
    return session


def _ensure_native_session_fields(session: dict[str, Any]) -> None:
    now = _utc_now()
    session.setdefault("schema_version", 1)
    session.setdefault("created_at", now)
    session.setdefault("updated_at", now)
    session.setdefault("current_scan_id", None)
    session.setdefault("items", {})
    session.setdefault("leases", {})
    session.setdefault("history", [])
    _ensure_handoff_state(session)
    session.setdefault(
        "loop_state",
        {
            "run_id": None,
            "status": "IDLE",
            "iteration": 0,
            "max_iterations": 0,
            "current_item_id": None,
            "last_error": "",
            "last_started_at": None,
            "last_completed_at": None,
        },
    )
    session.setdefault("metrics", {})


def _set_loop_state(
    session: dict,
    *,
    run_id: str,
    status: str,
    iteration: int,
    max_iterations: int,
    current_item_id: str | None = None,
    last_error: str = "",
) -> None:
    loop_state = session.setdefault("loop_state", {})
    loop_state.update(
        {
            "run_id": run_id,
            "status": status,
            "iteration": iteration,
            "max_iterations": max_iterations,
            "current_item_id": current_item_id,
            "last_error": last_error,
            "last_started_at": loop_state.get("last_started_at") or _utc_now(),
            "last_completed_at": _utc_now() if status in {"PASSED", "FAILED", "BLOCKED", "NEEDS_HUMAN"} else None,
        }
    )


def _recalc_native_metrics(session: dict[str, Any]) -> None:
    items = [item for item in session.get("items", {}).values() if isinstance(item, dict)]
    session["metrics"] = {
        "blocking_items_count": sum(1 for item in items if item.get("blocking")),
        "open_local_findings_count": sum(
            1 for item in items if item.get("item_kind") == "local_finding" and item.get("blocking")
        ),
        "unresolved_github_threads_count": sum(
            1
            for item in items
            if item.get("item_kind") == "github_thread"
            and str(item.get("status") or "").upper() not in {"CLOSED", "DROPPED"}
        ),
        "needs_human_items_count": sum(1 for item in items if item.get("needs_human")),
    }


def _read_findings_input(input_path: str | None) -> str:
    if input_path == "-":
        # Fail loud on an interactive TTY instead of blocking forever waiting for
        # EOF that will never arrive (#115). Piped-but-empty input still reaches
        # the explicit EMPTY_FINDINGS_INPUT_MESSAGE check downstream.
        if sys.stdin.isatty():
            raise FindingsFormatError(EMPTY_FINDINGS_INPUT_MESSAGE)
        return sys.stdin.read()
    if not input_path:
        return ""
    return Path(input_path).read_text(encoding="utf-8")


def _ingest_native_findings(
    session: dict,
    *,
    raw: str,
    source: str,
    sync: bool = False,
    scan_id: str | None = None,
    handoff_sha256: str | None = None,
) -> list[dict[str, Any]]:
    from gh_address_cr.evidence.ledger import record_new_item_observations

    if not raw.strip():
        raise FindingsFormatError(EMPTY_FINDINGS_INPUT_MESSAGE)
    format_source = "adapter" if source == "adapter" else "json"
    findings = []
    for finding in normalize_findings_payload(format_source, raw):
        if source != format_source:
            base = {key: value for key, value in finding.items() if key not in {"item_id", "item_kind", "source"}}
            finding = with_local_item_fields(source, base)
        findings.append(finding)
    items = session.setdefault("items", {})
    previous_item_ids = set(map(str, items))
    incoming_ids: set[str] = set()
    now = _utc_now()
    if scan_id:
        session["current_scan_id"] = scan_id
    for finding in findings:
        item_id = str(finding["item_id"])
        incoming_ids.add(item_id)
        existing = items.get(item_id)
        item = dict(existing) if isinstance(existing, dict) else {}
        normalized_finding = dict(finding)
        raw_severity = normalized_finding.pop("severity", None)
        item.update(normalized_finding)
        finding_severity = severity_evidence(
            raw_severity,
            source="producer_payload",
            raw_marker=str(raw_severity).strip() if raw_severity is not None else None,
            observed_from=source,
        )
        if finding_severity:
            apply_severity_evidence(item, finding_severity)
        elif raw_severity is not None:
            apply_severity_evidence(item, None)
        item.setdefault("created_at", now)
        item["updated_at"] = now
        item["status"] = "OPEN"
        item["state"] = "open"
        item["blocking"] = True
        item["handled"] = False
        item["needs_human"] = False
        item.setdefault("history", [])
        item.setdefault("reply_posted", False)
        item.setdefault("reply_url", None)
        item.setdefault("validation_commands", [])
        items[item_id] = item
    if sync:
        for item_id, item in list(items.items()):
            if not isinstance(item, dict) or item.get("item_kind") != "local_finding":
                continue
            if item.get("source") == source and item_id not in incoming_ids:
                item["status"] = "CLOSED"
                item["state"] = "closed"
                item["blocking"] = False
                item["handled"] = True
                item["handled_at"] = now
                item["updated_at"] = now
    handoff = _ensure_handoff_state(session)
    record_producer_result(
        session,
        source=source,
        findings=findings,
        sync_enabled=bool(sync),
        submitted_at=now,
        payload_sha256=handoff_sha256 or None,
    )
    if handoff_sha256:
        handoff["last_consumed_sha256"] = handoff_sha256
    record_new_item_observations(session, previous_item_ids, timestamp=now)
    return findings


def _write_native_action_request(repo: str, pr_number: str, item: dict, *, command: str, run_id: str) -> Path:
    request_path = _workspace_root(repo, pr_number) / f"loop-request-native-{run_id}-{uuid4().hex}.json"
    request = {
        "mode": "native-runtime-fixer",
        "repo": repo,
        "pr_number": str(pr_number),
        "run_id": run_id,
        "item": request_item_projection(item),
        "instructions": [
            "Inspect the selected item and decide one resolution: fix, clarify, defer, or reject.",
            "Submit structured evidence with `gh-address-cr agent submit` or rerun the originating command after recording the fix.",
        ],
        "resume_command": f"gh-address-cr {command} {repo} {pr_number}",
    }
    write_json_atomic(request_path, request)
    return request_path


def _first_blocking_item(session: dict[str, Any]) -> dict[str, Any] | None:
    for item in session.get("items", {}).values():
        if isinstance(item, dict) and item.get("blocking"):
            return item
    return None


def _first_local_item(session: dict[str, Any]) -> dict[str, Any] | None:
    for item in session.get("items", {}).values():
        if isinstance(item, dict) and item.get("item_kind") == "local_finding":
            return item
    return None


def _native_summary(
    *,
    command: str,
    repo: str,
    pr_number: str,
    status: str,
    reason_code: str,
    waiting_on: str | None,
    next_action: str,
    exit_code: int,
    session: dict,
    artifact_path: str | None = None,
    item: dict[str, Any] | None = None,
    include_threads: bool = False,
    diagnostics: dict[str, Any] | None = None,
    lean: bool = False,
) -> dict[str, Any]:
    raw_metrics = session.get("metrics")
    metrics: dict[str, Any] = raw_metrics if isinstance(raw_metrics, dict) else {}
    stack_context = session_store.cached_stack_context(session) or unavailable_stack_context(repo, pr_number).to_dict()
    stack_availability = str(stack_context.get("availability") or "unavailable")
    summary = {
        "status": status,
        "repo": repo,
        "pr_number": str(pr_number),
        "item_id": item.get("item_id") if item else None,
        "item_kind": item.get("item_kind") if item else None,
        "counts": {
            "blocking_items_count": metrics.get("blocking_items_count", 0),
            "open_local_findings_count": metrics.get("open_local_findings_count", 0),
            "unresolved_github_threads_count": metrics.get("unresolved_github_threads_count", 0),
            "needs_human_items_count": metrics.get("needs_human_items_count", 0),
        },
        "artifact_path": artifact_path or _default_artifact_path(repo, pr_number),
        "reason_code": reason_code,
        "waiting_on": waiting_on,
        "next_action": next_action,
        "exit_code": exit_code,
        # Inline pre-gate: not the authoritative completion proof. Only
        # `final-gate` (gate_scope=final) checks pending reviews and PR checks.
        "gate_scope": "inline",
        "completion_scope": "pull_request",
        "stack_context": stack_context,
        "stack_merge_readiness": "unknown" if stack_availability in {"unavailable", "invalid"} else "not_evaluated",
        "commands": summary_commands(repo, pr_number),
    }
    primary_action = project_primary_action(
        repo=repo,
        pr_number=str(pr_number),
        command=command,
        status=status,
        reason_code=reason_code,
        waiting_on=waiting_on,
        session=session,
    )
    summary["primary_action"] = primary_action
    summary["context"] = project_context_summary(
        session,
        selected_item_id=primary_action.get("item_id"),
    )
    if session:
        _record_recommendation_observation(repo, str(pr_number), session, primary_action)
    if diagnostics:
        summary["diagnostics"] = diagnostics
    if command == "threads" or include_threads:
        summary["threads"] = _native_thread_rows(session, lean=lean)
    return summary


def _record_recommendation_observation(
    repo: str,
    pr_number: str,
    session: dict[str, Any],
    action: dict[str, Any],
) -> None:
    metadata = session.setdefault("metadata", {})
    if not isinstance(metadata, dict):
        metadata = {}
        session["metadata"] = metadata
    previous = metadata.get("recommendation_observation")
    observation = build_recommendation_observation(session, action, emitted_at=_utc_now())
    repeated = isinstance(previous, dict) and previous.get("fingerprint") == observation["fingerprint"]
    suppressed = (
        isinstance(previous, dict)
        and previous.get("item_id") == observation.get("item_id")
        and previous.get("kind") in {"claim", "resolve"}
        and observation.get("kind") in {"publish", "wait"}
    )
    if not repeated:
        metadata["recommendation_observation"] = observation
        session_store.save_session(repo, pr_number, session)
    try:
        from gh_address_cr.otel_tracing import add_current_span_event

        has_runnable = action.get("command") is not None or bool(action.get("options"))
        add_current_span_event(
            "gh_address_cr.primary_action.projected",
            {
                "gh_address_cr.primary_action.kind": str(action["kind"]),
                "gh_address_cr.primary_action.executable": has_runnable,
                "gh_address_cr.primary_action.commands_to_first_action": 1 if has_runnable else 0,
                "gh_address_cr.primary_action.repeated": repeated,
                "gh_address_cr.primary_action.duplicate_suppressed": suppressed,
            },
        )
    except Exception:
        # Telemetry is deliberately fail-open and carries no repo or item identity.
        pass


def summary_commands(repo: str, pr_number: str) -> dict[str, str]:
    return command_templates.common_summary_commands(repo, pr_number)


def _native_thread_rows(session: dict, *, lean: bool = False) -> list[dict[str, Any]]:
    raw_items = session.get("items")
    items: dict[str, Any] = raw_items if isinstance(raw_items, dict) else {}
    rows = []
    alias_index = 0
    for item_id, item in sorted(items.items()):
        if not isinstance(item, dict) or item.get("item_kind") != "github_thread":
            continue
        alias_index += 1
        status = str(item.get("status") or "")
        state = str(item.get("state") or "")
        thread_id = item.get("thread_id") or item.get("origin_ref") or str(item_id).removeprefix("github-thread:")
        reply_evidence = item.get("reply_evidence") if isinstance(item.get("reply_evidence"), dict) else None
        base = {
            "item_id": str(item.get("item_id") or item_id),
            # Stable short per-session handle (T1..Tn) so agents can pass an alias to
            # `agent resolve` instead of transcribing a long, confusable item_id (#135).
            "alias": f"T{alias_index}",
            "thread_id": thread_id,
            "path": item.get("path"),
            "line": item.get("line"),
            "state": state or None,
            "status": status or None,
            "is_resolved": is_resolved_github_thread(item),
            "is_outdated": is_stale_or_outdated_github_thread(item),
            "accepted_response_present": isinstance(item.get("accepted_response"), dict),
        }
        if lean:
            base["claimable"] = is_claimable_github_thread(item)
            base["reply_evidence_present"] = bool(reply_evidence)
            rows.append(base)
            continue
        base.update(
            {
                "body": item.get("body"),
                "url": item.get("url"),
                "item_kind": "github_thread",
                "reply_evidence": reply_evidence,
            }
        )
        rows.append(base)
    return rows


def _blocking_local_items(session: dict[str, Any]) -> list[dict[str, Any]]:
    raw_items = session.get("items")
    items: dict[str, Any] = raw_items if isinstance(raw_items, dict) else {}
    return [
        item
        for item in items.values()
        if isinstance(item, dict) and item.get("item_kind") == "local_finding" and bool(item.get("blocking"))
    ]


def _auto_simple_local_gate_failed(result: core_gate.GateResult) -> bool:
    return any(
        code
        in {
            core_gate.FINAL_GATE_BLOCKING_LOCAL_ITEMS,
            core_gate.FINAL_GATE_MISSING_VALIDATION_EVIDENCE,
        }
        for code in result.failure_codes
    )


def _emit_auto_simple_not_eligible(
    *,
    command: str,
    repo: str,
    pr_number: str,
    run_id: str,
    max_iterations: int,
    session: dict,
    item: dict[str, Any] | None,
    human: bool,
    lean: bool,
) -> int:
    """Single emission point for the auto-simple-meets-local-findings block (#121)."""
    next_action = (
        "Auto-simple only handles GitHub review threads. Run normal review/findings/adapter workflow "
        "to handle local findings, then rerun this command."
    )
    _set_loop_state(
        session,
        run_id=run_id,
        status="BLOCKED",
        iteration=1,
        max_iterations=max_iterations,
        current_item_id=item.get("item_id") if item else None,
        last_error=next_action,
    )
    _recalc_native_metrics(session)
    session_store.save_session(repo, pr_number, session)
    summary = _native_summary(
        command=command,
        repo=repo,
        pr_number=pr_number,
        status="BLOCKED",
        reason_code="AUTO_SIMPLE_NOT_ELIGIBLE",
        waiting_on="local_findings",
        next_action=next_action,
        exit_code=5,
        session=session,
        item=item,
        include_threads=True,
        lean=lean,
    )
    _emit_native_summary(summary, human=human)
    return 5


def _write_simple_address_request(repo: str, pr_number: str, session: dict, *, command: str, run_id: str) -> Path:
    request_path = _workspace_root(repo, pr_number) / f"simple-address-request-{run_id}-{uuid4().hex}.json"
    threads = _native_thread_rows(session)
    claimable_item_ids = _claimable_github_thread_item_ids(threads)
    request = {
        "mode": "simple-address",
        "repo": repo,
        "pr_number": str(pr_number),
        "run_id": run_id,
        "source_command": command,
        "threads": threads,
        "claimable_item_ids": claimable_item_ids,
        "batch_response_skeleton": _batch_response_skeleton(claimable_item_ids),
        "instructions": [
            "Evaluate each unresolved GitHub review thread against the codebase and contract scope before editing code; pause for maintainer approval if a suggestion changes external contracts/defaults or involves a product trade-off.",
            "Resolve each single thread with an explicit --disposition and non-empty --why: use `agent resolve <item_id> --disposition fix --commit <sha> --files <paths> --summary <text> --why <text> --validation <cmd=passed>` for a verified in-scope fix, or `agent resolve <item_id> --disposition clarify|defer|reject --why <text>` when no code change is appropriate.",
            "When one set of files/validation evidence addresses multiple threads, run `agent next --batch` to write a BatchActionResponse skeleton, then `agent resolve --input <file>` with per-thread summary/why entries.",
            "Use `agent resolve --disposition fix --files <paths> --commit <sha> --validation <cmd=passed> --why <why>` only for a homogeneous repeated concern, and add `--stale` for STALE/outdated threads.",
            "To decline a repeated concern across matching threads with one shared reply, use `agent resolve --disposition clarify|defer|reject --files <paths> --why <why>`.",
            "After accepted evidence is present, run `agent publish`.",
        ],
        "commands": summary_commands(repo, pr_number),
    }
    write_json_atomic(request_path, request)
    return request_path


def _claimable_github_thread_item_ids(threads: list[dict[str, Any]]) -> list[str]:
    return [str(row["item_id"]) for row in threads if row.get("item_id") and is_claimable_github_thread(row)]


def _batch_response_skeleton(item_ids: list[str]) -> dict[str, Any]:
    return {
        "schema_version": PROTOCOL_VERSION,
        "agent_id": "<agent_id>",
        "resolution": "fix",
        "common": {
            "files": ["<file_path>"],
            "validation_commands": [{"command": "<test_command>", "result": "<passed|failed + key signal>"}],
            "fix_reply": {
                "test_command": "<test_command>",
                "test_result": "<passed|failed + key signal>",
            },
        },
        "items": [
            {
                "item_id": item_id,
                "request_id": "<request_id from agent next>",
                "lease_id": "<lease_id from agent next>",
                "summary": "<per-thread fix summary>",
                "why": "<why this fixes this review thread>",
            }
            for item_id in item_ids
        ],
    }


def _parse_native_high_level_args(command: str, args: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog=f"gh-address-cr {command}", add_help=False)
    parser.add_argument("repo")
    parser.add_argument("pr_number")
    if command == "adapter":
        parser.add_argument("adapter_cmd", nargs=argparse.REMAINDER)
        parsed = parser.parse_args(args)
        if parsed.adapter_cmd and parsed.adapter_cmd[0] == "--":
            parsed.adapter_cmd = parsed.adapter_cmd[1:]
        parsed.input = None
        parsed.source = None
        parsed.sync = False
        parsed.handoff_sha256 = None
        parsed.scan_id = None
        parsed.audit_id = None
        parsed.snapshot = None
        parsed.max_iterations = 1
        parsed.lean = False
        parsed.summary = False
        parsed.auto_simple = False
        return parsed
    parser.add_argument("adapter_cmd", nargs="*")
    if command == "review":
        parser.add_argument("--auto-simple", action="store_true")
    parser.add_argument("--input")
    parser.add_argument("--source")
    parser.add_argument("--sync", action="store_true")
    parser.add_argument("--handoff-sha256")
    parser.add_argument("--scan-id")
    parser.add_argument("--audit-id")
    parser.add_argument("--snapshot")
    parser.add_argument("--max-iterations", type=int, default=1)
    parser.add_argument("--lean", action="store_true")
    parser.add_argument("--summary", action="store_true")
    parsed, unknown = parser.parse_known_args(args)
    if unknown:
        parsed.adapter_cmd.extend(unknown)
    if parsed.adapter_cmd and parsed.adapter_cmd[0] == "--":
        parsed.adapter_cmd = parsed.adapter_cmd[1:]
    if not hasattr(parsed, "auto_simple"):
        parsed.auto_simple = False
    return parsed


def _run_adapter_command(argv: list[str]) -> tuple[str | None, str | None]:
    if not argv:
        return None, "adapter requires <adapter_cmd...> after <owner/repo> <pr_number>."
    import time

    from opentelemetry.trace import SpanKind, Status, StatusCode

    from gh_address_cr.core.otel_semconv import (
        ERROR_CATEGORY,
        ERROR_EXPECTED,
        ERROR_TYPE,
        GH_ADDRESS_CR_ADAPTER_SPAN_NAME,
        PROCESS_EXECUTABLE_NAME,
        PROCESS_EXIT_CODE,
        PROCESS_PID,
    )
    from gh_address_cr.core.telemetry import SessionTelemetry
    from gh_address_cr.core.telemetry_safety import (
        classify_workflow_span_layer,
        subprocess_operation,
        workflow_step_span_attributes,
    )
    from gh_address_cr.core.telemetry_safety import (
        split_inline_env_assignments as _split_inline_env_assignments,
    )
    from gh_address_cr.otel_tracing import set_current_span_attributes, start_child_span

    start_time = time.time()
    result = None
    error: str | None = None
    error_type = "_OTHER"
    exit_code = 1
    adapter_label = subprocess_operation(argv)
    run_argv, inline_env = _split_inline_env_assignments(argv)
    if not run_argv:
        return None, "adapter requires an executable after inline environment assignments."
    layer = classify_workflow_span_layer(
        has_independent_duration=True,
        has_independent_count=True,
        has_error_boundary=True,
        externally_visible=True,
    )
    span_attributes: dict[str, str | bool | int | float | Sequence[str]] = {
        **workflow_step_span_attributes(step_name="adapter", step_kind=layer),
        "gh_address_cr.adapter.command_label": adapter_label,
        "gh_address_cr.adapter.timeout_seconds": ADAPTER_TIMEOUT_SECONDS,
        PROCESS_EXECUTABLE_NAME: os.path.basename(run_argv[0]),
    }
    with start_child_span(
        GH_ADDRESS_CR_ADAPTER_SPAN_NAME,
        kind=SpanKind.CLIENT,
        attributes=span_attributes,
    ) as span:
        try:
            run_env = None
            if inline_env:
                run_env = os.environ.copy()
                run_env.update(inline_env)
            process = subprocess.Popen(
                run_argv,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=run_env,
            )
            set_current_span_attributes({PROCESS_PID: process.pid})
            try:
                stdout, stderr = process.communicate(timeout=ADAPTER_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
                try:
                    process.kill()
                except OSError:
                    pass
                try:
                    process.communicate(timeout=5.0)
                except (subprocess.TimeoutExpired, OSError):
                    pass
                raise
            result = subprocess.CompletedProcess(
                args=run_argv,
                returncode=process.returncode,
                stdout=stdout,
                stderr=stderr,
            )
            exit_code = result.returncode
        except subprocess.TimeoutExpired as exc:
            error_type = "timeout"
            exit_code = 124
            error = str(exc)
        except Exception as exc:
            error = str(exc)
        finally:
            set_current_span_attributes(
                {
                    "gh_address_cr.adapter.command_label": adapter_label,
                    "gh_address_cr.adapter.exit_code": exit_code,
                    PROCESS_EXIT_CODE: exit_code,
                }
            )
            if exit_code != 0:
                set_current_span_attributes(
                    {
                        ERROR_TYPE: error_type,
                        ERROR_CATEGORY: "timeout" if error_type == "timeout" else "dependency",
                        ERROR_EXPECTED: False,
                    }
                )
                span.set_status(Status(StatusCode.ERROR))
            try:
                SessionTelemetry.get_instance().record(
                    command=adapter_label,
                    start_time=start_time,
                    end_time=time.time(),
                    exit_code=exit_code,
                )
            except Exception as exc:  # intentionally broad: telemetry must not break command execution
                from gh_address_cr.core.command_runner import telemetry_debug_enabled

                if telemetry_debug_enabled():
                    sys.stderr.write(f"Telemetry record failed: {type(exc).__name__}: {exc}\n")

    if error is not None:
        return None, error
    if result is None:
        return None, "Adapter command failed before producing a result."
    if result.returncode != 0:
        return None, result.stderr or f"Adapter command failed with exit code {result.returncode}."
    return result.stdout, None


def _emit_native_summary(summary: dict, *, human: bool) -> None:
    note_command_reason_code(summary.get("reason_code"))
    _persist_machine_summary(str(summary["repo"]), str(summary["pr_number"]), summary)
    if human:
        status = summary["status"]
        if status == "PASSED":
            print("Review workflow PASSED")
        elif status == "BLOCKED":
            print("Review workflow BLOCKED")
            print(summary["next_action"])
        else:
            print(f"Review workflow {status}")
        action = summary["primary_action"]
        print(f"Next: {action['kind']}")
        if action.get("command"):
            print(action["command"])
        elif action.get("options"):
            for option_name, option_command in action["options"].items():
                print(f"- {option_name}: {option_command}")
        print(action["why_now"])
        return
    write_json_summary(summary)


@contextmanager
def _high_level_phase(command: str, phase: str) -> Iterator[dict[str, str | int | float]]:
    from gh_address_cr.otel_tracing import add_current_span_event

    started_at = time.monotonic()
    add_current_span_event(
        "gh_address_cr.high_level.phase.start",
        {
            "gh_address_cr.high_level.command": command,
            "gh_address_cr.high_level.phase": phase,
        },
    )
    end_attributes: dict[str, str | int | float] = {}
    try:
        yield end_attributes
    finally:
        payload: dict[str, str | int | float] = {
            "gh_address_cr.high_level.command": command,
            "gh_address_cr.high_level.phase": phase,
            "gh_address_cr.high_level.elapsed_ms": round((time.monotonic() - started_at) * 1000, 3),
        }
        payload.update(end_attributes)
        add_current_span_event("gh_address_cr.high_level.phase.end", payload)


def _emit_session_error_summary(
    command: str, repo: str, pr_number: str, exc: session_store.SessionError, *, human: bool, lean: bool
) -> int:
    guidance = session_store.session_error_guidance(exc)
    summary = _native_summary(
        command=command,
        repo=repo,
        pr_number=pr_number,
        status="BLOCKED",
        reason_code=guidance["reason_code"],
        waiting_on=guidance["waiting_on"],
        next_action=guidance["next_action"],
        exit_code=5,
        session={},
        lean=lean,
    )
    summary["retryable"] = guidance["retryable"]
    _emit_native_summary(summary, human=human)
    return 5


class HighLevelReviewRuntime:
    def _run_preflight_checks(
        self, command: str, parsed: Any, repo: str, pr_number: str
    ) -> tuple[int | None, str | None]:
        if parsed.sync and not parsed.source:
            summary = _build_preflight_summary(
                command,
                repo,
                pr_number,
                status="BLOCKED",
                exit_code=2,
                reason_code="INVALID_FINDINGS_INPUT",
                waiting_on="findings_input",
                next_action="`--sync` requires an explicit --source so missing findings stay scoped to one producer.",
            )
            write_json_summary(summary)
            return 2, None
        if command in {"review", "findings"} and parsed.input:
            try:
                preloaded = _read_findings_input(parsed.input)
                if not preloaded.strip():
                    raise FindingsFormatError(EMPTY_FINDINGS_INPUT_MESSAGE)
                return None, preloaded
            except (FindingsFormatError, OSError) as exc:
                summary = _build_preflight_summary(
                    command,
                    repo,
                    pr_number,
                    status="BLOCKED",
                    exit_code=2,
                    reason_code="INVALID_FINDINGS_INPUT",
                    waiting_on="findings_input",
                    next_action=str(exc),
                )
                write_json_summary(summary)
                return 2, None
        return None, None

    def _ingest_and_load_threads(
        self,
        command: str,
        parsed: Any,
        session: dict[str, Any],
        preloaded_findings_input: str | None,
        repo: str,
        pr_number: str,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        if command in {"review", "findings"} and parsed.input:
            _ingest_native_findings(
                session,
                raw=preloaded_findings_input or "",
                source=parsed.source or "json",
                sync=parsed.sync,
                scan_id=parsed.scan_id,
                handoff_sha256=parsed.handoff_sha256,
            )
        elif command == "adapter":
            try:
                raw, error = _run_adapter_command(parsed.adapter_cmd)
            finally:
                # A caller-supplied adapter may switch the active gh account; never reuse a login read before it ran.
                GitHubClient.reset_process_cache()
            if error:
                raise FindingsFormatError(error)
            _ingest_native_findings(
                session,
                raw=raw or "",
                source=parsed.source or "adapter",
                sync=parsed.sync,
                scan_id=parsed.scan_id,
            )

        remote_threads: list[dict[str, Any]] = []
        if command in {"address", "review", "threads", "adapter"}:
            from gh_address_cr.evidence.ledger import record_new_item_observations

            client = GitHubClient()
            # The four lookups are independent reads: issue them together and consume the
            # outcomes in the original order so error precedence is unchanged.
            stack_outcome, threads_outcome, checks_outcome, files_outcome = gather_reads(
                lambda: client.get_stack_context(repo, pr_number),
                lambda: client.list_threads(repo, pr_number),
                lambda: client.list_pr_checks(repo, pr_number),
                lambda: client.list_pr_files(repo, pr_number),
            )
            try:
                stack_context = stack_outcome.unwrap()
            except Exception:
                stack_context = unavailable_stack_context(repo, pr_number, observed_at=_utc_now())
            session_store.cache_pull_request_context(session, stack_context.to_dict())
            try:
                from gh_address_cr.core.telemetry_safety import stack_telemetry_attributes
                from gh_address_cr.otel_tracing import add_current_span_event

                add_current_span_event(
                    "gh_address_cr.stack.discovered",
                    stack_telemetry_attributes(stack_context),
                )
            except Exception:
                pass
            remote_threads = threads_outcome.unwrap()
            previous_item_ids = set(map(str, session.get("items") or {}))
            session = core_gate.session_with_remote_threads(session, remote_threads)
            record_new_item_observations(session, previous_item_ids, timestamp=_utc_now())
            metadata = session.setdefault("metadata", {})
            if isinstance(metadata, dict):
                try:
                    checks = checks_outcome.unwrap()
                    if not isinstance(checks, list):
                        checks = []
                    counts: dict[str, int] = {}
                    for check in checks:
                        bucket = str(check.get("bucket") or "unknown").lower()
                        counts[bucket] = counts.get(bucket, 0) + 1
                    metadata["check_summary"] = {
                        "availability": "present",
                        "counts": counts,
                    }
                except GitHubNoChecksError:
                    metadata["check_summary"] = {"availability": "present", "counts": {}}
                except GitHubError as exc:
                    metadata["check_summary"] = {
                        "availability": "unavailable",
                        "counts": {},
                        "diagnostic_code": exc.reason_code,
                    }
                try:
                    changed_files = files_outcome.unwrap()
                    metadata["changed_files"] = changed_files if isinstance(changed_files, list) else []
                except GitHubError as exc:
                    metadata["changed_files"] = []
                    metadata["changed_files_diagnostic_code"] = exc.reason_code
        return session, remote_threads

    def _handle_format_error(
        self,
        exc: Exception,
        command: str,
        repo: str,
        pr_number: str,
        run_id: str,
        max_iterations: int,
        session: dict[str, Any],
        human: bool,
        lean: bool,
    ) -> int:
        _set_loop_state(
            session,
            run_id=run_id,
            status="BLOCKED",
            iteration=1,
            max_iterations=max_iterations,
            last_error=str(exc),
        )
        _recalc_native_metrics(session)
        session_store.save_session(repo, pr_number, session)
        summary = _native_summary(
            command=command,
            repo=repo,
            pr_number=pr_number,
            status="BLOCKED",
            reason_code="INVALID_FINDINGS_INPUT",
            waiting_on="findings_input",
            next_action=str(exc),
            exit_code=2,
            session=session,
            lean=lean,
        )
        _emit_native_summary(summary, human=human)
        return 2

    def _handle_github_error(
        self,
        exc: GitHubError,
        command: str,
        repo: str,
        pr_number: str,
        run_id: str,
        max_iterations: int,
        session: dict[str, Any],
        human: bool,
        lean: bool,
    ) -> int:
        _set_loop_state(
            session,
            run_id=run_id,
            status="BLOCKED",
            iteration=1,
            max_iterations=max_iterations,
            last_error=str(exc),
        )
        _recalc_native_metrics(session)
        session_store.save_session(repo, pr_number, session)
        summary = _native_summary(
            command=command,
            repo=repo,
            pr_number=pr_number,
            status="BLOCKED",
            reason_code=exc.reason_code,
            waiting_on=github_waiting_on(exc.diagnostics),
            next_action=str(exc),
            exit_code=5,
            session=session,
            diagnostics=exc.diagnostics,
            lean=lean,
        )
        _emit_native_summary(summary, human=human)
        return 5

    def handle(self, command: str, passthrough_args: list[str], *, human: bool, lean: bool = False) -> int:
        parsed = _parse_native_high_level_args(command, passthrough_args)
        lean = bool(lean or parsed.lean or parsed.summary)
        try:
            return self._handle_parsed(command, parsed, human=human, lean=lean)
        except session_store.SessionError as exc:
            # Loading and every later save can fail on persistence; each keeps its own reason code.
            return _emit_session_error_summary(command, parsed.repo, str(parsed.pr_number), exc, human=human, lean=lean)

    def _handle_parsed(self, command: str, parsed: argparse.Namespace, *, human: bool, lean: bool) -> int:
        from gh_address_cr.otel_tracing import add_current_span_event

        repo = parsed.repo
        pr_number = str(parsed.pr_number)
        run_id = parsed.audit_id or f"native-{_utc_now().replace(':', '-')}"
        auto_simple = command == "address" or (command == "review" and bool(parsed.auto_simple))

        with _high_level_phase(command, "preflight") as phase:
            exit_code, preloaded_findings_input = self._run_preflight_checks(command, parsed, repo, pr_number)
            phase["gh_address_cr.high_level.exit_code"] = exit_code if exit_code is not None else 0
        if exit_code is not None:
            return exit_code

        with _high_level_phase(command, "session"):
            session = _load_or_create_session(repo, pr_number)
        _set_loop_state(session, run_id=run_id, status="ACTIVE", iteration=1, max_iterations=parsed.max_iterations)

        try:
            with _high_level_phase(command, "ingest"):
                session, remote_threads = self._ingest_and_load_threads(
                    command, parsed, session, preloaded_findings_input, repo, pr_number
                )
            _recalc_native_metrics(session)
            if auto_simple and _blocking_local_items(session):
                return _emit_auto_simple_not_eligible(
                    command=command,
                    repo=repo,
                    pr_number=pr_number,
                    run_id=run_id,
                    max_iterations=parsed.max_iterations,
                    session=session,
                    item=_blocking_local_items(session)[0],
                    human=human,
                    lean=lean,
                )
            with _high_level_phase(command, "gate"):
                result = core_gate.evaluate_final_gate(session, remote_threads=remote_threads)
        except (FindingsFormatError, OSError) as exc:
            return self._handle_format_error(
                exc, command, repo, pr_number, run_id, parsed.max_iterations, session, human, lean
            )
        except GitHubError as exc:
            return self._handle_github_error(
                exc, command, repo, pr_number, run_id, parsed.max_iterations, session, human, lean
            )

        if auto_simple and not result.passed:
            add_current_span_event(
                "gh_address_cr.high_level.phase.end",
                {
                    "gh_address_cr.high_level.command": command,
                    "gh_address_cr.high_level.phase": "emit_summary",
                    "gh_address_cr.high_level.status": "blocked",
                },
            )
            if _auto_simple_local_gate_failed(result):
                return _emit_auto_simple_not_eligible(
                    command=command,
                    repo=repo,
                    pr_number=pr_number,
                    run_id=run_id,
                    max_iterations=parsed.max_iterations,
                    session=session,
                    item=_first_local_item(session) or _first_blocking_item(session),
                    human=human,
                    lean=lean,
                )
            item = _first_blocking_item(session)
            request_path = _write_simple_address_request(repo, pr_number, session, command=command, run_id=run_id)
            next_action = (
                "Evaluate each GitHub review thread and record an explicit disposition (`fix`, `clarify`, `defer`, or `reject`) "
                f"via `gh-address-cr agent resolve`, then run `gh-address-cr agent publish {repo} {pr_number}` and rerun this command."
            )
            if lean:
                next_action += (
                    " Full thread bodies are stored in `artifact_path` "
                    f"(or run `{command_templates.threads_full(repo, pr_number)}` instead of raw `gh` queries)."
                )
            _set_loop_state(
                session,
                run_id=run_id,
                status="BLOCKED",
                iteration=1,
                max_iterations=parsed.max_iterations,
                current_item_id=item.get("item_id") if item else None,
                last_error=next_action,
            )
            _recalc_native_metrics(session)
            session_store.save_session(repo, pr_number, session)
            summary = _native_summary(
                command=command,
                repo=repo,
                pr_number=pr_number,
                status="BLOCKED",
                reason_code="WAITING_FOR_SIMPLE_ADDRESS",
                waiting_on="agent_fix",
                next_action=next_action,
                exit_code=5,
                session=session,
                artifact_path=str(request_path),
                item=item,
                include_threads=True,
                lean=lean,
            )
            _emit_native_summary(summary, human=human)
            return 5

        if not result.passed:
            add_current_span_event(
                "gh_address_cr.high_level.phase.end",
                {
                    "gh_address_cr.high_level.command": command,
                    "gh_address_cr.high_level.phase": "emit_summary",
                    "gh_address_cr.high_level.status": "blocked",
                },
            )
            item = _first_blocking_item(session)
            artifact_path = None
            reason_code = "BLOCKING_ITEMS_REMAIN"
            waiting_on = "unresolved_items"
            next_action = result.to_machine_summary()["next_action"]
            if item and item.get("item_kind") == "local_finding":
                request_path = _write_native_action_request(repo, pr_number, item, command=command, run_id=run_id)
                artifact_path = str(request_path)
                reason_code = "WAITING_FOR_FIX"
                waiting_on = "human_fix"
                next_action = (
                    "Address the finding by running: "
                    f"`gh-address-cr submit-action {request_path} --resolution <fix|clarify|defer|reject> "
                    f"--note <note> -- gh-address-cr {command} {repo} {pr_number}`"
                )
            _set_loop_state(
                session,
                run_id=run_id,
                status="BLOCKED",
                iteration=1,
                max_iterations=parsed.max_iterations,
                current_item_id=item.get("item_id") if item else None,
                last_error=next_action,
            )
            _recalc_native_metrics(session)
            session_store.save_session(repo, pr_number, session)
            summary = _native_summary(
                command=command,
                repo=repo,
                pr_number=pr_number,
                status="BLOCKED",
                reason_code=reason_code,
                waiting_on=waiting_on,
                next_action=next_action,
                exit_code=5,
                session=session,
                artifact_path=artifact_path,
                item=item,
                lean=lean,
            )
            _emit_native_summary(summary, human=human)
            return 5

        add_current_span_event(
            "gh_address_cr.high_level.phase.end",
            {
                "gh_address_cr.high_level.command": command,
                "gh_address_cr.high_level.phase": "emit_summary",
                "gh_address_cr.high_level.status": "passed",
            },
        )
        _set_loop_state(session, run_id=run_id, status="PASSED", iteration=1, max_iterations=parsed.max_iterations)
        _recalc_native_metrics(session)
        session_store.save_session(repo, pr_number, session)
        next_action = "No action required."
        if command == "findings":
            next_action = (
                f"Run `gh-address-cr review {repo} {pr_number}` to continue PR orchestration, "
                "including GitHub thread handling and final-gate checks."
            )
        summary = _native_summary(
            command=command,
            repo=repo,
            pr_number=pr_number,
            status="PASSED",
            reason_code="PASSED",
            waiting_on=None,
            next_action=next_action,
            exit_code=0,
            session=session,
            include_threads=auto_simple,
            lean=lean,
        )
        _emit_native_summary(summary, human=human)
        return 0

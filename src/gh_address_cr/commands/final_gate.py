from __future__ import annotations

import argparse
import hashlib
import json
import math
import shutil
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from gh_address_cr.core.telemetry_models import EfficiencyReportPayload

from gh_address_cr.commands.common import (
    emit_scope_resolution_error,
    maybe_prepend_implicit_scope,
    output_session_error,
    prepend_optional,
    write_json_summary,
)
from gh_address_cr.core import command_templates as core_command_templates
from gh_address_cr.core import cr_metrics as core_cr_metrics
from gh_address_cr.core import gate as core_gate
from gh_address_cr.core import paths as core_paths
from gh_address_cr.core import protocol_codes as core_protocol_codes
from gh_address_cr.core import session as session_store
from gh_address_cr.core import stack_gate as core_stack_gate
from gh_address_cr.core import telemetry as core_telemetry
from gh_address_cr.core.io import write_json_atomic
from gh_address_cr.core.telemetry_reporting import error_prone_flag
from gh_address_cr.core.telemetry_runtime import note_command_reason_code
from gh_address_cr.github.client import GitHubClient


def _parse_final_gate_args(
    repo: str | None, pr_number: str | None, passthrough: list[str]
) -> tuple[argparse.Namespace | None, int | None]:
    parser = argparse.ArgumentParser(
        prog="gh-address-cr final-gate",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    output_group = parser.add_mutually_exclusive_group()
    output_group.add_argument("--machine", action="store_true", help="Emit structured machine-readable JSON.")
    output_group.add_argument("--human", action="store_true", help="Emit human-oriented narrative text (default).")
    auto_group = parser.add_mutually_exclusive_group()
    auto_group.add_argument("--auto-clean", dest="auto_clean", action="store_true")
    auto_group.add_argument("--no-auto-clean", dest="auto_clean", action="store_false")
    parser.set_defaults(auto_clean=True)
    parser.add_argument("--audit-id", default="default")
    parser.add_argument("--snapshot", default="")
    parser.add_argument("--stack", action="store_true", help="Evaluate the bottom-up stack segment through this PR.")
    checks_group = parser.add_mutually_exclusive_group()
    checks_group.add_argument("--require-checks", action="store_true", help="Require all PR checks to be green.")
    checks_group.add_argument(
        "--require-required-checks",
        action="store_true",
        help="Require required PR checks to be green.",
    )
    parser.add_argument("repo")
    parser.add_argument("pr_number")
    scoped_args = prepend_optional(repo, prepend_optional(pr_number, passthrough))
    scoped_args, scope_error = maybe_prepend_implicit_scope(scoped_args)
    if scope_error is not None:
        return None, emit_scope_resolution_error(scope_error)
    return parser.parse_args(scoped_args), None

def _archive_and_clean_workspace_if_passed(
    parsed: argparse.Namespace,
    result: core_gate.GateResult | core_stack_gate.StackGateResult,
    summary_path: Path,
    telemetry_report: EfficiencyReportPayload | None,
) -> tuple[Path, EfficiencyReportPayload | None]:
    if result.passed and parsed.auto_clean:
        workspace_path = session_store.workspace_dir(parsed.repo, parsed.pr_number)
        archive_target = archive_and_clean_workspace(parsed.repo, parsed.pr_number, parsed.audit_id)
        if archive_target is not None:
            summary_path = archive_target / summary_path.name
            if telemetry_report is not None:
                paths = core_paths.SessionPaths(parsed.repo, parsed.pr_number)
                archived_report_path = archive_target / paths.efficiency_report_file.name
                telemetry_report["report_artifact"] = str(archived_report_path)
                # replace_path_occurrences rebuilds the mapping with identical
                # keys, so the result still satisfies EfficiencyReportPayload.
                telemetry_report = cast(
                    "EfficiencyReportPayload",
                    replace_path_occurrences(
                        telemetry_report,
                        str(workspace_path),
                        str(archive_target),
                    ),
                )
                rewrite_archived_efficiency_report_path(summary_path, telemetry_report["report_artifact"])
                rewrite_archived_efficiency_report_artifact(archived_report_path, telemetry_report)
                rewrite_archived_cr_metrics_artifact(
                    archive_target / "cr-metrics.json",
                    original_workspace=workspace_path,
                    archive_target=archive_target,
                )
                rewrite_archived_summary_paths(
                    summary_path,
                    original_workspace=workspace_path,
                    archive_target=archive_target,
                )
                rewrite_archived_audit_artifacts(
                    archive_target,
                    original_workspace=workspace_path,
                    summary_path=summary_path,
                    telemetry_report=telemetry_report,
                )
    return summary_path, telemetry_report


def _emit_machine_summary(
    result: core_gate.GateResult,
    summary_path: Path,
    telemetry_report: EfficiencyReportPayload | None,
    lifecycle_report: dict[str, Any] | None = None,
) -> None:
    machine_summary = result.to_machine_summary()
    if summary_path:
        machine_summary["artifact_path"] = str(summary_path)
    if telemetry_report is not None:
        machine_summary["telemetry"] = {
            "coverage_label": telemetry_report["coverage_label"],
            "report_artifact": telemetry_report.get("report_artifact"),
            "total_events": telemetry_report.get("total_events"),
            "success_rate": telemetry_report.get("success_rate"),
            "inefficiency_flags": telemetry_report.get("inefficiency_flags", []),
            "diagnostics": telemetry_report.get("diagnostics", []),
        }
        completion_summary = build_completion_summary_model(
            result,
            telemetry_report,
            lifecycle_report=lifecycle_report,
        )
        machine_summary["completion_summary"] = completion_summary
        machine_summary["completion_summary_line"] = completion_summary["line"]
        machine_summary["completion_summary_guidance"] = build_completion_summary_guidance(
            result,
            telemetry_report,
            summary_path=summary_path,
            include_sha256=True,
            lifecycle_report=lifecycle_report,
        )
    write_json_summary(machine_summary)


def _handle_stack_final_gate(parsed: argparse.Namespace, *, machine_requested: bool) -> int:
    try:
        stack_result = core_stack_gate.run_stack_gate(
            parsed.repo,
            parsed.pr_number,
            github_client=GitHubClient(),
            snapshot_path=parsed.snapshot or None,
            require_checks=parsed.require_checks,
            require_required_checks=parsed.require_required_checks,
        )
    except FileNotFoundError as exc:
        report_final_gate_error(
            parsed.repo,
            parsed.pr_number,
            "FINAL_GATE_INPUT_MISSING",
            str(exc),
            2,
            machine_requested=machine_requested,
            completion_scope="stack_segment",
            stack_merge_readiness="unknown",
        )
        return 2
    except core_stack_gate.StackContextDiscoveryError as exc:
        from gh_address_cr.github.errors import GitHubAuthError

        message = f"Stack final gate failed to evaluate: {exc}"
        is_auth = isinstance(getattr(exc, "__cause__", None), GitHubAuthError)
        next_action = (
            "Authenticate GitHub CLI with `gh auth login`, then rerun "
            f"`{core_command_templates.final_gate_stack(parsed.repo, parsed.pr_number)}`."
            if is_auth
            else (
                "Restore GitHub stack context, then rerun "
                f"`{core_command_templates.final_gate_stack(parsed.repo, parsed.pr_number)}`."
            )
        )
        report_final_gate_error(
            parsed.repo,
            parsed.pr_number,
            "STACK_CONTEXT_UNAVAILABLE",
            message,
            5,
            machine_requested=machine_requested,
            waiting_on="github_auth" if is_auth else "stack_context",
            completion_scope="stack_segment",
            stack_merge_readiness="unknown",
            next_action=next_action,
            commands={
                "address": core_command_templates.address(parsed.repo, parsed.pr_number),
                "final_gate_stack": core_command_templates.final_gate_stack(parsed.repo, parsed.pr_number),
            },
        )
        if is_auth and not machine_requested:
            print("GitHub CLI `gh` is not authenticated. Run `gh auth login` before rerunning.", file=sys.stderr)
        return 5
    except Exception as exc:
        message = f"Stack final gate failed to evaluate: {exc}"
        report_final_gate_error(
            parsed.repo,
            parsed.pr_number,
            "FINAL_GATE_EVALUATION_FAILED",
            message,
            5,
            machine_requested=machine_requested,
            completion_scope="stack_segment",
            stack_merge_readiness="unknown",
        )
        return 5
    note_command_reason_code(stack_result.blocking_reason_code)
    _emit_final_gate_dispositions_telemetry(
        _stack_layer_projection(stack_result).resolved_disposition_counts(),
        checks_evaluated=stack_result.check_requirement is not None,
    )
    stack_payload = stack_result.to_machine_summary()
    stack_artifact, stack_telemetry = write_stack_final_gate_artifacts(
        parsed.repo,
        parsed.pr_number,
        parsed.audit_id,
        stack_result,
    )
    stack_artifact, archived_stack_telemetry = _archive_and_clean_workspace_if_passed(
        parsed,
        stack_result,
        stack_artifact,
        stack_telemetry,
    )
    stack_telemetry = archived_stack_telemetry or stack_telemetry
    lifecycle_report = load_lifecycle_report(stack_artifact.parent / "cr-metrics.json")
    stack_payload["artifact_path"] = str(stack_artifact)
    stack_payload["telemetry"] = {
        "coverage_label": stack_telemetry["coverage_label"],
        "report_artifact": stack_telemetry.get("report_artifact"),
        "total_events": stack_telemetry.get("total_events"),
        "success_rate": stack_telemetry.get("success_rate"),
        "confidence": stack_telemetry.get("confidence"),
        "sources": stack_telemetry.get("sources", []),
        "total_observed_duration_ms": stack_telemetry.get("total_observed_duration_ms"),
        "slowest_operations": stack_telemetry.get("slowest_operations", []),
        "error_prone_operations": stack_telemetry.get("error_prone_operations", []),
        "inefficiency_flags": stack_telemetry.get("inefficiency_flags", []),
        "diagnostics": stack_telemetry.get("diagnostics", []),
    }
    if stack_result.passed:
        completion_summary = build_stack_completion_summary_model(
            stack_result,
            stack_telemetry,
            lifecycle_report=lifecycle_report,
        )
        stack_payload["completion_summary"] = completion_summary
        stack_payload["completion_summary_line"] = completion_summary["line"]
        stack_payload["completion_summary_guidance"] = build_stack_completion_summary_guidance(
            stack_result,
            stack_telemetry,
            summary_path=stack_artifact,
            lifecycle_report=lifecycle_report,
        )
    if machine_requested:
        write_json_summary(stack_payload)
    else:
        emit_stack_final_gate_result(
            stack_result, stack_artifact, stack_telemetry, lifecycle_report=lifecycle_report
        )
    if not stack_result.passed and not machine_requested:
        blocked_member = (
            f" at PR #{stack_result.first_blocked_pr_number}"
            if stack_result.first_blocked_pr_number
            else ""
        )
        print(
            f"\nStack gate FAILED: {stack_result.reason_code}{blocked_member}. "
            "Do not send completion summary.",
            file=sys.stderr,
        )
    return stack_result.exit_code


def handle_final_gate(repo: str | None, pr_number: str | None, passthrough: list[str]) -> int:
    if repo in {"-h", "--help"} or pr_number in {"-h", "--help"} or passthrough[:1] in (["-h"], ["--help"]):
        print(
            "usage: gh-address-cr final-gate <owner/repo> <pr_number> [--stack] [--no-auto-clean] [--require-checks|--require-required-checks]"
        )
        return 0

    parsed, error_code = _parse_final_gate_args(repo, pr_number, passthrough)
    if error_code is not None:
        return error_code
    assert parsed is not None
    try:
        session_store.validate_pr_target(parsed.repo, parsed.pr_number)
    except session_store.SessionError as exc:
        return output_session_error(exc, repo=parsed.repo, pr_number=parsed.pr_number)

    machine_requested = bool(parsed.machine)

    if parsed.stack:
        return _handle_stack_final_gate(parsed, machine_requested=machine_requested)

    try:
        # The gate's GitHub calls are reads and its only write is the session save,
        # so a rerun from fresh state after a concurrent commit is equivalent.
        result = session_store.retry_on_stale_revision(
            lambda: core_gate.Gatekeeper().run(
                parsed.repo,
                parsed.pr_number,
                snapshot_path=parsed.snapshot or None,
                require_checks=parsed.require_checks,
                require_required_checks=parsed.require_required_checks,
            )
        )
    except session_store.SessionError as exc:
        return output_session_error(exc, repo=parsed.repo, pr_number=parsed.pr_number)
    except FileNotFoundError as exc:
        report_final_gate_error(
            parsed.repo, parsed.pr_number, "FINAL_GATE_INPUT_MISSING", str(exc), 2, machine_requested=machine_requested
        )
        return 2
    except Exception as exc:
        message = f"Final gate failed to evaluate: {exc}"
        report_final_gate_error(
            parsed.repo, parsed.pr_number, "FINAL_GATE_EVALUATION_FAILED", message, 5, machine_requested=machine_requested
        )
        return 5

    note_command_reason_code(result.reason_code)
    _emit_final_gate_dispositions_telemetry(
        result.resolved_disposition_counts(),
        checks_evaluated=result.check_requirement is not None,
    )
    telemetry_report: EfficiencyReportPayload | None
    summary_path, telemetry_report = write_native_final_gate_artifacts(
        parsed.repo, parsed.pr_number, parsed.audit_id, result
    )
    summary_path, telemetry_report = _archive_and_clean_workspace_if_passed(
        parsed, result, summary_path, telemetry_report
    )
    lifecycle_report = load_lifecycle_report(summary_path.parent / "cr-metrics.json")
    if parsed.machine:
        _emit_machine_summary(result, summary_path, telemetry_report, lifecycle_report)
    else:
        emit_final_gate_result(
            result,
            summary_path=summary_path,
            telemetry_report=telemetry_report,
            lifecycle_report=lifecycle_report,
        )
    if not result.passed:
        print(f"\nGate FAILED: {final_gate_failure_message(result)}. Do not send completion summary.", file=sys.stderr)
        return result.exit_code

    return 0


def build_stack_completion_summary_line(
    result: core_stack_gate.StackGateResult,
    telemetry_report: EfficiencyReportPayload,
    *,
    lifecycle_report: dict[str, Any] | None = None,
) -> str:
    return build_stack_completion_summary_model(
        result,
        telemetry_report,
        lifecycle_report=lifecycle_report,
    )["line"]


def _emit_final_gate_dispositions_telemetry(
    disposition_counts: dict[str, int],
    *,
    checks_evaluated: bool = False,
) -> None:
    """Emit bounded integer disposition counts and checks flag on the current span (fail-open)."""
    try:
        from gh_address_cr.core import otel_semconv
        from gh_address_cr.otel_tracing import add_current_span_event

        add_current_span_event(
            otel_semconv.GH_ADDRESS_CR_FINAL_GATE_DISPOSITIONS_EVENT,
            {
                otel_semconv.GH_ADDRESS_CR_DISPOSITION_FIX_COUNT: int(disposition_counts.get("fix", 0)),
                otel_semconv.GH_ADDRESS_CR_DISPOSITION_CLARIFY_COUNT: int(disposition_counts.get("clarify", 0)),
                otel_semconv.GH_ADDRESS_CR_DISPOSITION_DEFER_COUNT: int(disposition_counts.get("defer", 0)),
                otel_semconv.GH_ADDRESS_CR_DISPOSITION_REJECT_COUNT: int(disposition_counts.get("reject", 0)),
                otel_semconv.GH_ADDRESS_CR_FINAL_GATE_CHECKS_EVALUATED: bool(checks_evaluated),
            },
        )
    except Exception:
        return


def _format_disposition_summary(disposition_counts: dict[str, int]) -> str:
    return ", ".join(f"{key}={int(disposition_counts.get(key, 0))}" for key in core_gate.DISPOSITION_KEYS)


def _stack_layer_projection(result: core_stack_gate.StackGateResult) -> core_gate.GateResult:
    summary = result.to_machine_summary()
    observed_counts = summary.get("counts") or {}
    observed_dispositions = summary.get("disposition_counts") or {}
    counts = {key: _safe_int(observed_counts.get(key), default=0) for key in core_gate.COUNT_KEYS}
    dispositions = {key: _safe_int(observed_dispositions.get(key), default=0) for key in core_gate.DISPOSITION_KEYS}
    return core_gate.GateResult(
        repo=result.repo,
        pr_number=result.selected_pr_number,
        counts=counts,
        failure_codes=[result.reason_code] if result.reason_code else [],
        check_requirement=result.check_requirement,
        stack_context=result.stack_context.to_dict(),
        disposition_counts=dispositions,
    )


def build_stack_completion_summary_model(
    result: core_stack_gate.StackGateResult,
    telemetry_report: EfficiencyReportPayload,
    *,
    lifecycle_report: dict[str, Any] | None = None,
) -> dict[str, str]:
    model = build_completion_summary_model(
        _stack_layer_projection(result),
        telemetry_report,
        lifecycle_report=lifecycle_report,
    )
    status = "PASSED" if result.passed else "FAILED"
    layer_prefix = f"[gh-address-cr: {status} | "
    suffix = model["line"].removeprefix(layer_prefix)
    model["line"] = (
        f"[gh-address-cr stack: {status} | scope: stack segment through PR #{result.selected_pr_number} | "
        f"members: {len(result.covered_pr_numbers)} | {suffix}"
    )
    model["markdown"] = _completion_markdown(model["line"])
    return model


def build_stack_completion_summary_guidance(
    result: core_stack_gate.StackGateResult,
    telemetry_report: EfficiencyReportPayload,
    *,
    summary_path: Path,
    lifecycle_report: dict[str, Any] | None = None,
) -> str:
    projection = _stack_layer_projection(result)
    guidance = build_completion_summary_guidance(
        projection,
        telemetry_report,
        summary_path=summary_path,
        include_sha256=True,
        lifecycle_report=lifecycle_report,
    )
    guidance = guidance.replace(
        _completion_markdown(build_completion_summary_line(projection, telemetry_report, lifecycle_report=lifecycle_report)),
        _completion_markdown(build_stack_completion_summary_line(result, telemetry_report, lifecycle_report=lifecycle_report)),
        1,
    )
    return guidance.replace(
        build_completion_summary_line(projection, telemetry_report, lifecycle_report=lifecycle_report),
        build_stack_completion_summary_line(result, telemetry_report, lifecycle_report=lifecycle_report),
        1,
    ).replace(
        "Recommended user-facing completion summary:",
        "Recommended user-facing stack completion summary:",
        1,
    )


def emit_stack_final_gate_result(
    result: core_stack_gate.StackGateResult,
    summary_path: Path,
    telemetry_report: EfficiencyReportPayload,
    *,
    lifecycle_report: dict[str, Any] | None = None,
) -> None:
    projection = _stack_layer_projection(result)
    covered = ", ".join(f"#{number}" for number in result.covered_pr_numbers)
    print(f"Stack segment {'PASSED' if result.passed else 'BLOCKED'}: {covered or 'none'}")
    if result.passed:
        print("Verified: 0 Unresolved Threads found")
        print("Verified: 0 Pending Reviews found")
        if result.check_requirement:
            print("Verified: 0 Non-green PR Checks found")
        print(f"Session blocking items: {projection.counts['blocking_items_count']}")
        for note in result.advisory_notes():
            print(f"Note: {note}")
    else:
        print(f"Gate FAILED: {result.reason_code or 'STACK_MEMBER_BLOCKED'}")
        if result.first_blocked_pr_number:
            print(f"First blocked PR: #{result.first_blocked_pr_number}")
        print(f"Next action: {result.to_machine_summary()['next_action']}")
    print()
    print("== Machine Gate Diagnostics ==")
    for key in core_gate.COUNT_KEYS:
        print(f"{key}={projection.counts[key]}")
    print(f"reason_code={result.reason_code or 'PASSED'}")
    print(f"exit_code={result.exit_code}")
    print()
    print("== Agent Efficiency Summary ==")
    print(f"telemetry_coverage_label={telemetry_report['coverage_label']}")
    print(f"telemetry_total_events={telemetry_report['total_events']}")
    print(f"telemetry_success_rate={telemetry_report['success_rate']:.1f}")
    print(f"telemetry_sources={telemetry_sources_summary(telemetry_report)}")
    print(f"telemetry_diagnostics={telemetry_diagnostics_summary(telemetry_report)}")
    if telemetry_report["inefficiency_flags"]:
        print("telemetry_inefficiency_flags=" + "; ".join(telemetry_report["inefficiency_flags"]))
    else:
        print("telemetry_inefficiency_flags=none")
    print(f"Efficiency report path: {telemetry_report.get('report_artifact') or 'N/A'}")
    _emit_lifecycle_summary(lifecycle_report)
    print(f"Audit summary path: {summary_path}")
    print(f"Audit summary sha256: {read_file_sha256(summary_path)}")
    if result.reason_code == core_protocol_codes.STACK_CONTEXT_STALE:
        print("\nStack context changed during evaluation. Do not send completion summary.")
    else:
        print("\n== PR Completion Summary Guidance ==")
        print(build_stack_completion_summary_guidance(
            result, telemetry_report, summary_path=summary_path, lifecycle_report=lifecycle_report
        ))


def write_stack_final_gate_artifacts(
    repo: str,
    pr_number: str,
    audit_id: str,
    result: core_stack_gate.StackGateResult,
) -> tuple[Path, EfficiencyReportPayload]:
    paths = core_paths.SessionPaths(repo, pr_number)
    paths.workspace_dir.mkdir(parents=True, exist_ok=True)
    artifact = paths.workspace_dir / "stack-audit-summary.md"
    telemetry_report = core_telemetry.build_efficiency_report(repo, pr_number)
    gate_completed_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat() if result.passed else None
    lifecycle_report: dict[str, Any] | None = None
    lifecycle_diagnostics: list[str] = []
    try:
        lifecycle_report = core_cr_metrics.build_cr_summary(
            repo,
            pr_number,
            gate_completed_at=gate_completed_at,
        )
    except Exception as exc:
        lifecycle_report = write_unavailable_lifecycle_report(
            paths.workspace_dir / "cr-metrics.json",
            repo=repo,
            pr_number=pr_number,
            error=exc,
        )
    projection = _stack_layer_projection(result)
    lines = [
        "# Stack Audit Summary",
        "",
        f"- repo: {repo}",
        f"- selected_pr: {pr_number}",
        f"- run_id: {audit_id or 'default'}",
        "- completion_scope: stack_segment",
        f"- status: {'passed' if result.passed else 'failed'}",
        f"- reason_code: {result.reason_code or 'PASSED'}",
        f"- covered_member_count: {len(result.covered_pr_numbers)}",
        f"- check_requirement: {result.check_requirement or 'none'}",
        *[f"- {key}: {projection.counts[key]}" for key in core_gate.COUNT_KEYS],
        f"- telemetry_coverage_label: {telemetry_report['coverage_label']}",
        f"- telemetry_total_events: {telemetry_report.get('total_events', 0)}",
        f"- telemetry_success_rate: {_safe_float(telemetry_report.get('success_rate'), default=0.0):.1f}",
        f"- telemetry_sources: {telemetry_sources_summary(telemetry_report)}",
        f"- telemetry_diagnostics: {telemetry_diagnostics_summary(telemetry_report)}",
        f"- telemetry_inefficiency_flags: {', '.join(telemetry_report.get('inefficiency_flags') or []) or 'none'}",
        f"- efficiency_report_artifact: {paths.efficiency_report_file.name}",
        f"- cr_metrics_status: {lifecycle_report.get('status', 'SUCCESS') if lifecycle_report else 'UNAVAILABLE'}",
        f"- cr_metrics_artifact: {'cr-metrics.json' if lifecycle_report else 'unavailable'}",
        "- cr_metrics_diagnostics: "
        + (
            "; ".join([*lifecycle_diagnostics, *(lifecycle_report.get("diagnostics", []) if lifecycle_report else [])])
            or "none"
        ),
    ]
    if result.passed:
        lines.extend(
            [
                "",
                "## Stack Completion Summary",
                build_stack_completion_summary_line(
                    result,
                    telemetry_report,
                    lifecycle_report=lifecycle_report,
                ),
            ]
        )
    advisory_notes = result.advisory_notes()
    if advisory_notes:
        lines.extend(["", "## Advisory Notes", *[f"- {note}" for note in advisory_notes]])
    write_json_atomic(paths.workspace_dir / "stack-gate-result.json", result.to_machine_summary())
    artifact.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return artifact, telemetry_report


def report_final_gate_error(
    repo: str,
    pr_number: str,
    reason_code: str,
    message: str,
    exit_code: int,
    *,
    machine_requested: bool,
    waiting_on: str = "final_gate",
    completion_scope: str | None = None,
    stack_merge_readiness: str | None = None,
    next_action: str | None = None,
    commands: dict[str, str] | None = None,
) -> None:
    """Report a final-gate failure that happened before a gate result existed.

    The reason code is recorded for telemetry in both output modes; only machine mode
    writes the JSON summary, while human mode prints the message to stderr.
    """
    if not machine_requested:
        note_command_reason_code(reason_code)
        print(message, file=sys.stderr)
        return
    payload = {
        "status": "BLOCKED",
        "reason_code": reason_code,
        "next_action": next_action or message,
        "waiting_on": waiting_on,
        "exit_code": exit_code,
        "repo": repo,
        "pr_number": str(pr_number),
        "counts": {},
        "failure_codes": [reason_code],
    }
    if completion_scope is not None:
        payload["gate_scope"] = "final"
        payload["completion_scope"] = completion_scope
    if stack_merge_readiness is not None:
        payload["stack_merge_readiness"] = stack_merge_readiness
    if commands is not None:
        payload["commands"] = commands
    write_json_summary(payload)


def rewrite_archived_efficiency_report_path(summary_path: Path, report_artifact: str) -> None:
    try:
        lines = summary_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    updated = []
    for line in lines:
        if line.startswith("- efficiency_report_path:"):
            updated.append(f"- efficiency_report_path: {report_artifact}")
        elif line.strip().startswith("- Efficiency Report:"):
            leading = line[: line.find("-")]
            updated.append(f"{leading}- Efficiency Report: {report_artifact}")
        elif line.strip().startswith("- Audit Summary:"):
            leading = line[: line.find("-")]
            updated.append(f"{leading}- Audit Summary: {summary_path}")
        else:
            updated.append(line)
    try:
        summary_path.write_text("\n".join(updated) + "\n", encoding="utf-8")
    except OSError:
        return


def rewrite_archived_efficiency_report_artifact(report_path: Path, telemetry_report: EfficiencyReportPayload) -> None:
    try:
        current = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        core_telemetry._log_telemetry_failure("read/decode archived report", exc)
        current = {}
    current.update(telemetry_report)
    current["report_artifact"] = str(report_path)
    try:
        if report_path.is_dir():
            shutil.rmtree(report_path)
        write_json_atomic(report_path, current)
    except OSError:
        return


def rewrite_archived_cr_metrics_artifact(
    report_path: Path,
    *,
    original_workspace: Path,
    archive_target: Path,
) -> None:
    if not report_path.is_file():
        return
    try:
        payload = json.loads(report_path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            return
        rewritten = replace_path_occurrences(payload, str(original_workspace), str(archive_target))
        write_json_atomic(report_path, rewritten)
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return


def rewrite_archived_summary_paths(
    summary_path: Path,
    *,
    original_workspace: Path,
    archive_target: Path,
) -> None:
    try:
        text = summary_path.read_text(encoding="utf-8")
        summary_path.write_text(
            text.replace(str(original_workspace), str(archive_target)),
            encoding="utf-8",
        )
    except OSError:
        return


def rewrite_archived_audit_artifacts(
    archive_target: Path,
    *,
    original_workspace: Path,
    summary_path: Path,
    telemetry_report: EfficiencyReportPayload,
) -> None:
    summary_sha256 = read_file_sha256(summary_path)
    for path in (archive_target / "audit.jsonl", archive_target / "trace.jsonl"):
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        updated_lines: list[str] = []
        changed = False
        for line in lines:
            if not line.strip():
                updated_lines.append(line)
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                updated_lines.append(line)
                continue
            rewritten = replace_path_occurrences(entry, str(original_workspace), str(archive_target))
            if isinstance(rewritten, dict):
                if path.name == "audit.jsonl":
                    details = rewritten.get("details")
                    if isinstance(details, dict):
                        details["summary_file"] = str(summary_path)
                        details["summary_sha256"] = summary_sha256
                        details["efficiency_report"] = dict(telemetry_report)
                elif path.name == "trace.jsonl":
                    rewritten["efficiency_report_path"] = telemetry_report["report_artifact"]
            changed = changed or rewritten != entry
            updated_lines.append(json.dumps(rewritten, sort_keys=True))
        if changed:
            try:
                path.write_text("\n".join(updated_lines) + "\n", encoding="utf-8")
            except OSError:
                continue


def replace_path_occurrences(value: object, original_path: str, archived_path: str) -> object:
    if isinstance(value, str):
        return value.replace(original_path, archived_path)
    if isinstance(value, list):
        return [replace_path_occurrences(item, original_path, archived_path) for item in value]
    if isinstance(value, dict):
        return {key: replace_path_occurrences(nested, original_path, archived_path) for key, nested in value.items()}
    return value


def read_file_sha256(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return "unavailable"


def load_lifecycle_report(path: Path) -> dict[str, Any] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def write_unavailable_lifecycle_report(
    path: Path,
    *,
    repo: str,
    pr_number: str,
    error: Exception,
) -> dict[str, Any]:
    report: dict[str, Any] = {
        "schema_version": core_cr_metrics.LIFECYCLE_SCHEMA_VERSION,
        "completeness": "unavailable",
        "status": "UNAVAILABLE",
        "reason_code": "CR_SUMMARY_UNAVAILABLE",
        "repo": repo,
        "pr_number": str(pr_number),
        "diagnostics": [f"cr-metrics projection unavailable: {type(error).__name__}"],
        "report_artifact": str(path),
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(path, report)
    except OSError:
        pass
    return report


def build_completion_summary_line(
    result: core_gate.GateResult,
    telemetry_report: EfficiencyReportPayload,
    *,
    lifecycle_report: dict[str, Any] | None = None,
) -> str:
    return build_completion_summary_model(result, telemetry_report, lifecycle_report=lifecycle_report)["line"]


def build_completion_summary_model(
    result: core_gate.GateResult,
    telemetry_report: EfficiencyReportPayload,
    *,
    lifecycle_report: dict[str, Any] | None = None,
) -> dict[str, str]:
    status_str = "PASSED" if result.passed else "FAILED"
    unresolved_threads = result.counts.get("unresolved_remote_threads_count", 0)
    pending_reviews = result.counts.get("pending_current_login_review_count", 0)
    checks_failed = result.counts.get("pr_checks_failed_count", 0)
    checks_pending = result.counts.get("pr_checks_pending_count", 0)
    checks_concise = f"{checks_failed}/{checks_pending}" if result.check_requirement else "N/A"

    coverage = telemetry_report.get("coverage_label") or "unavailable"
    total_events = _safe_int(telemetry_report.get("total_events"), default=0)
    success_rate = _safe_float(telemetry_report.get("success_rate"), default=0.0)
    confidence = str(telemetry_report.get("confidence") or _default_confidence_for_coverage(coverage))
    coverage_note = _coverage_note(coverage, confidence, total_events, success_rate)
    source_summary = _source_summary(telemetry_report.get("sources"))
    duration_summary = _duration_summary(telemetry_report.get("total_observed_duration_ms"))
    top_operation_summary = _top_operation_summary(telemetry_report.get("slowest_operations"))
    issue_summary = _issue_summary(telemetry_report, success_rate=success_rate, total_events=total_events)
    artifact_summary = str(telemetry_report.get("report_artifact") or "N/A")
    lifecycle_summary = _lifecycle_summary(lifecycle_report)
    lifecycle_status = str(lifecycle_report.get("status") or "UNKNOWN") if lifecycle_report else "UNAVAILABLE"
    lifecycle_completeness = (
        str(lifecycle_report.get("completeness") or "unknown") if lifecycle_report else "unavailable"
    )
    lifecycle_diagnostics = lifecycle_report.get("diagnostics") if lifecycle_report else []
    lifecycle_diagnostic_count = len(lifecycle_diagnostics) if isinstance(lifecycle_diagnostics, list) else 0
    lifecycle_artifact_summary = (
        str(lifecycle_report.get("report_artifact") or "N/A") if lifecycle_report else "N/A"
    )
    dispositions = result.resolved_disposition_counts()
    disposition_summary = _format_disposition_summary(dispositions)
    has_dispositions = sum(dispositions.values()) > 0
    line = (
        f"[gh-address-cr: {status_str} | "
        f"threads: {unresolved_threads} | "
        f"reviews: {pending_reviews} | "
        f"checks: {checks_concise} | "
        f"{f'dispositions: {disposition_summary} | ' if has_dispositions else ''}"
        f"telemetry: {coverage}/{confidence} ({total_events} events, {success_rate:.1f}%"
        f"{_coverage_line_suffix(coverage)}) | "
        f"sources: {source_summary} | "
        f"duration: {duration_summary} | "
        f"{top_operation_summary} | "
        f"{lifecycle_summary + ' | ' if lifecycle_summary else ''}"
        f"issues: {issue_summary}]"
    )
    return {
        "markdown": _completion_markdown(line),
        "line": line,
        "disposition_summary": disposition_summary,
        "coverage_note": coverage_note,
        "source_summary": source_summary,
        "duration_summary": duration_summary,
        "top_operation_summary": top_operation_summary,
        "issue_summary": issue_summary,
        "artifact_summary": artifact_summary,
        "lifecycle_summary": lifecycle_summary,
        "lifecycle_status": lifecycle_status,
        "lifecycle_completeness": lifecycle_completeness,
        "lifecycle_diagnostic_count": str(lifecycle_diagnostic_count),
        "lifecycle_artifact_summary": lifecycle_artifact_summary,
    }


def _completion_markdown(line: str) -> str:
    """Render the canonical compact metrics as readable, non-authoritative Markdown."""
    fields = line.removeprefix("[").removesuffix("]").split(" | ")
    rows = [f"**{fields[0]}**", "", "| Review status | Value |", "| --- | --- |"]
    labels = {"threads": "Unresolved threads", "reviews": "Pending reviews", "checks": "Checks"}
    details = []
    for field in fields[1:]:
        key, _, value = field.partition(": ")
        if key in labels:
            if key == "checks":
                value = "Not required" if value == "N/A" else f"{value} (failed/pending)"
            rows.append(f"| {labels[key]} | {value} |")
        elif key == "issues" and value != "none":
            details.extend(["", "**Attention**", "", *[f"- {item}" for item in value.split("; ")]])
        else:
            details.append(f"- **{key.capitalize()}**: {value}")
    return "\n".join([*rows, "", *details])


def _lifecycle_summary(report: dict[str, Any] | None) -> str:
    if not isinstance(report, dict):
        return ""
    aggregates = report.get("aggregates")
    if not isinstance(aggregates, dict):
        return ""
    eligible = _safe_int(aggregates.get("eligible_items"), default=0)
    if eligible <= 0:
        return ""
    excluded = _safe_int(aggregates.get("excluded_items"), default=0)
    duration = aggregates.get("observed_to_verified_ms")
    duration = duration if isinstance(duration, dict) else {}
    median = _safe_int(duration.get("median"), default=0)
    p90 = _safe_int(duration.get("p90"), default=0)
    first_pass = aggregates.get("first_pass_verified_rate")
    first_pass = first_pass if isinstance(first_pass, dict) else {}
    numerator = _safe_int(first_pass.get("numerator"), default=0)
    denominator = _safe_int(first_pass.get("denominator"), default=0)
    rate = _safe_float(first_pass.get("rate"), default=0.0) * 100
    return (
        f"lifecycle: {eligible} eligible/{excluded} excluded, "
        f"verified p50 {_format_duration(median)}, p90 {_format_duration(p90)}, "
        f"first-pass {numerator}/{denominator} ({rate:.1f}%)"
    )


def _default_confidence_for_coverage(coverage: str) -> str:
    if coverage == "complete":
        return "high"
    if coverage in {"partial", "runtime-only"}:
        return "medium"
    return "low"


def _coverage_line_suffix(coverage: str) -> str:
    if coverage == "runtime-only":
        return "; runtime only, no host import"
    return ""


def _coverage_note(coverage: str, confidence: str, total_events: int, success_rate: float) -> str:
    base = f"{coverage} telemetry with {confidence} confidence, {total_events} events, and {success_rate:.1f}% success."
    if coverage == "runtime-only":
        return f"{base} host telemetry was not imported; metrics cover runtime command events only."
    if coverage == "complete":
        return f"{base} Runtime and imported host telemetry were both available."
    if coverage == "partial":
        return f"{base} Some telemetry sources were unavailable or incomplete."
    return f"{base} No usable efficiency telemetry was available."


def _source_summary(value: object) -> str:
    if not isinstance(value, list):
        return "none"
    rows: list[str] = []
    for source in value:
        if not isinstance(source, dict):
            continue
        name = str(source.get("source") or "unknown")
        event_count = _safe_int(source.get("event_count"), default=0)
        rows.append(f"{name} {event_count}")
    return "; ".join(rows) if rows else "none"


def _duration_summary(value: object) -> str:
    duration_ms = _safe_int(value, default=0)
    if duration_ms <= 0:
        return "no observed duration"
    return f"{_format_duration(duration_ms)} observed"


def _top_operation_summary(value: object) -> str:
    if not isinstance(value, list) or not value:
        return "slowest: none"
    first = next((row for row in value if isinstance(row, dict)), None)
    if first is None:
        return "slowest: none"
    operation = str(first.get("operation") or "unknown")
    duration_ms = _safe_int(first.get("duration_ms"), default=0)
    status = str(first.get("status") or "unknown")
    if duration_ms <= 0:
        return f"slowest: {operation} {status}"
    return f"slowest: {operation} {_format_duration(duration_ms)} {status}"


def _issue_summary(telemetry_report: EfficiencyReportPayload, *, success_rate: float, total_events: int) -> str:
    parts: list[str] = []
    if total_events > 0 and success_rate < 100.0:
        parts.append(f"success {success_rate:.1f}%")
    operation_parts: list[str] = []
    # Each error-prone row also yields an inefficiency flag; the compact form below
    # replaces that flag so the line names every operation once (Spec 039 R4).
    covered_flags: set[str] = set()
    error_rows = telemetry_report.get("error_prone_operations")
    if isinstance(error_rows, list):
        for row in error_rows[:2]:
            if not isinstance(row, dict):
                continue
            normalized = {
                "operation": str(row.get("operation") or "unknown"),
                "failures": _safe_int(row.get("failures"), default=0),
                "timeouts": _safe_int(row.get("timeouts"), default=0),
                "retries": _safe_int(row.get("retries"), default=0),
            }
            covered_flags.add(error_prone_flag(normalized))
            operation_parts.append(
                f"{normalized['operation']} failures={normalized['failures']} "
                f"timeouts={normalized['timeouts']} retries={normalized['retries']}"
            )
    flags = [flag for flag in _string_list(telemetry_report.get("inefficiency_flags")) if flag not in covered_flags]
    if flags:
        parts.append("flags: " + "; ".join(flags))
    parts.extend(operation_parts)
    diagnostics = _string_list(telemetry_report.get("diagnostics"))
    if diagnostics:
        parts.append("diagnostics: " + "; ".join(diagnostics[:2]))
    return "; ".join(parts) if parts else "none"


def _format_duration(duration_ms: int) -> str:
    if duration_ms >= 1000:
        return f"{duration_ms / 1000:.1f}s"
    return f"{duration_ms}ms"


def _safe_int(value: object, *, default: int) -> int:
    try:
        if value is None:
            return default
        if isinstance(value, float):
            return int(value) if math.isfinite(value) else default
        parsed = int(cast(Any, value))
        return parsed
    except (OverflowError, TypeError, ValueError):
        return default


def _safe_float(value: object, *, default: float) -> float:
    try:
        if value is None:
            return default
        parsed = float(cast(Any, value))
        return parsed if math.isfinite(parsed) else default
    except (TypeError, ValueError):
        return default


def _string_list(value: object) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [text for item in value if (text := str(item).strip())]
    if isinstance(value, str):
        text = value.strip()
        return [text] if text else []
    return []


def _gather_attention_items(
    coverage: str,
    total_events: int,
    success_rate: float,
    inefficiency_flags: list[str],
    flags_str: str,
    telemetry_diagnostics: list[str],
    telemetry_diagnostics_str: str,
    result: core_gate.GateResult,
    threads_checks_remain: bool,
) -> tuple[list[str], list[str]]:
    abnormal_implications = []
    abnormal_names = []

    if coverage not in {"complete", "runtime-only"}:
        abnormal_names.append(f"incomplete telemetry coverage ({coverage})")
        if coverage == "unavailable":
            desc = "Telemetry coverage is unavailable. No usable efficiency telemetry events exist for the current session."
        else:
            desc = (
                f"Telemetry coverage is {coverage} (not complete). Some agent interactions or tool runs "
                "were not fully recorded in telemetry, which might make efficiency tracking partially incomplete."
            )
        abnormal_implications.append(f"- {desc}")

    if total_events > 0 and success_rate < 100.0:
        abnormal_names.append(f"success rate below 100% ({success_rate:.1f}%)")
        abnormal_implications.append(
            f"- Telemetry success rate is {success_rate:.1f}% (below 100%). Some tool calls, actions, "
            "or validation runs encountered errors or retries during the session."
        )

    if inefficiency_flags:
        abnormal_names.append(f"inefficiency flags present ({flags_str})")
        abnormal_implications.append(
            f"- Inefficiency flags detected: {flags_str}. This indicates potential execution friction, "
            "redundant tool calls, or loop behaviors that occurred during the session."
        )

    if telemetry_diagnostics:
        abnormal_names.append("telemetry diagnostics present")
        abnormal_implications.append(f"- Telemetry diagnostics: {telemetry_diagnostics_str}")

    if threads_checks_remain:
        remain_details = []
        unresolved_threads = result.counts.get("unresolved_remote_threads_count", 0)
        pending_reviews = result.counts.get("pending_current_login_review_count", 0)
        blocking_items = result.counts.get("blocking_items_count", 0)
        missing_reply = result.counts.get("github_threads_missing_reply_count", 0)
        missing_validation = result.counts.get("missing_validation_evidence_count", 0)
        logic_validation_blocking = result.counts.get("logic_validation_blocking_count", 0)
        checks_failed = result.counts.get("pr_checks_failed_count", 0)
        checks_pending = result.counts.get("pr_checks_pending_count", 0)
        checks_not_green = result.counts.get("pr_checks_not_green_count", 0)

        if unresolved_threads > 0:
            remain_details.append(f"{unresolved_threads} unresolved threads")
        if pending_reviews > 0:
            remain_details.append(f"{pending_reviews} pending reviews")
        if checks_not_green > 0:
            remain_details.append(
                f"{checks_not_green} non-green checks ({checks_failed} failed, {checks_pending} pending)"
            )
        if blocking_items > 0:
            remain_details.append(f"{blocking_items} blocking items")
        if missing_reply > 0:
            remain_details.append(f"{missing_reply} threads missing reply")
        if missing_validation > 0:
            remain_details.append(f"{missing_validation} local items missing validation")
        if logic_validation_blocking > 0:
            remain_details.append(f"{logic_validation_blocking} blocking logic-validation signals")
        remain_str = ", ".join(remain_details)
        abnormal_names.append(f"unresolved threads/checks/blocking items ({remain_str})")
        abnormal_implications.append(
            f"- Session contains unresolved items: {remain_str}. "
            "PR completion is blocked until all threads are resolved, reviews submitted, checks pass, reply/validation evidence is recorded, and all blocking items are addressed."
        )
    return abnormal_implications, abnormal_names


def build_completion_summary_guidance(
    result: core_gate.GateResult,
    telemetry_report: EfficiencyReportPayload,
    summary_path: Path | None,
    *,
    include_sha256: bool = True,
    lifecycle_report: dict[str, Any] | None = None,
) -> str:
    unresolved_threads = result.counts.get("unresolved_remote_threads_count", 0)
    pending_reviews = result.counts.get("pending_current_login_review_count", 0)
    blocking_local = result.counts.get("blocking_local_items_count", 0)
    blocking_github = result.counts.get("blocking_github_items_count", 0)
    missing_reply = result.counts.get("github_threads_missing_reply_count", 0)
    missing_validation = result.counts.get("missing_validation_evidence_count", 0)
    blocking_items = result.counts.get("blocking_items_count", 0)
    logic_validation_blocking = result.counts.get("logic_validation_blocking_count", 0)

    checks_failed = result.counts.get("pr_checks_failed_count", 0)
    checks_not_green = result.counts.get("pr_checks_not_green_count", 0)

    coverage = telemetry_report.get("coverage_label") or "unavailable"
    total_events = _safe_int(telemetry_report.get("total_events"), default=0)
    success_rate = _safe_float(telemetry_report.get("success_rate"), default=0.0)
    inefficiency_flags = _string_list(telemetry_report.get("inefficiency_flags"))
    flags_str = "; ".join(inefficiency_flags) if inefficiency_flags else "none"
    telemetry_diagnostics = [
        diagnostic for diagnostic in _string_list(telemetry_report.get("diagnostics")) if diagnostic.strip()
    ]
    telemetry_diagnostics_str = "; ".join(telemetry_diagnostics)
    report_artifact = telemetry_report.get("report_artifact") or "N/A"

    summary_path_str = str(summary_path) if summary_path else "N/A"
    metrics_line = build_completion_summary_line(
        result,
        telemetry_report,
        lifecycle_report=lifecycle_report,
    )

    audit_summary_line = f"- Audit Summary: {summary_path_str}"
    if include_sha256 and summary_path:
        summary_sha256 = read_file_sha256(summary_path)
        audit_summary_line += f" (sha256: {summary_sha256})"

    threads_checks_remain = (
        unresolved_threads > 0
        or pending_reviews > 0
        or blocking_items > 0
        or blocking_local > 0
        or blocking_github > 0
        or missing_reply > 0
        or missing_validation > 0
        or logic_validation_blocking > 0
        or checks_not_green > 0
        or checks_failed > 0
    )

    abnormal_implications, abnormal_names = _gather_attention_items(
        coverage,
        total_events,
        success_rate,
        inefficiency_flags,
        flags_str,
        telemetry_diagnostics,
        telemetry_diagnostics_str,
        result,
        threads_checks_remain,
    )

    header = (
        "Recommended user-facing completion summary:"
        if result.passed
        else "Gate FAILED: Do not send completion summary. Recommended status update:"
    )
    lines = [
        header,
        "",
        _completion_markdown(metrics_line),
        "",
        "Report artifacts:",
        "",
        f"{audit_summary_line}",
        f"- Efficiency Report: {report_artifact}",
        *(
            [f"- CR Lifecycle Report: {lifecycle_report.get('report_artifact', 'N/A')}"]
            if lifecycle_report is not None
            else []
        ),
        "",
        "Machine compatibility reference (do not paste into the user-facing summary):",
        f"{metrics_line}",
    ]

    if abnormal_implications:
        lines.extend(
            [
                "",
                "### Attention Items & Implications",
                *abnormal_implications,
                "",
                "> [!IMPORTANT]",
                "> One or more metrics are abnormal. You MUST explain the implications of these metrics in your completion summary rather than just pasting raw fields.",
                ">",
                "> **IMPLICATION PROMPT**:",
                f"> Please explain the impact of: {', '.join(abnormal_names)}.",
            ]
        )

    return "\n".join(lines)


def emit_final_gate_result(
    result: core_gate.GateResult,
    *,
    summary_path: Path | None = None,
    telemetry_report: EfficiencyReportPayload | None = None,
    lifecycle_report: dict[str, Any] | None = None,
) -> None:
    print("== Final Freshness Check ==")
    print(f"Unresolved thread count: {result.counts['unresolved_remote_threads_count']}")
    print(f"Pending review count: {result.counts['pending_current_login_review_count']}")
    if result.check_requirement:
        print(
            "PR checks: "
            f"{result.counts['pr_checks_failed_count']} failed, "
            f"{result.counts['pr_checks_pending_count']} pending "
            f"({result.check_requirement})"
        )
    else:
        print(
            "PR checks: not evaluated (pass --require-checks or --require-required-checks "
            "to gate on CI; asynchronous CI or review bots may still be running)"
        )
    print()
    if result.passed:
        print("Final gate PASSED")
        print("\n== Gate Result ==")
        print("Verified: 0 Unresolved Threads found")
        print("Verified: 0 Pending Reviews found")
        if result.check_requirement:
            print("Verified: 0 Non-green PR Checks found")
        print(f"Session blocking items: {result.counts['blocking_items_count']}")
        print(f"Dispositions: {_format_disposition_summary(result.resolved_disposition_counts())}")
        for note in result.advisory_notes():
            print(f"Note: {note}")
    else:
        print("Final gate BLOCKED")
        print("\n== Gate Result ==")
        print(f"Gate FAILED: {final_gate_failure_message(result)}")
        print(f"Dispositions: {_format_disposition_summary(result.resolved_disposition_counts())}")
        print(f"Next action: {result.to_machine_summary()['next_action']}")
    print()
    print("== Machine Gate Diagnostics ==")
    for key in core_gate.COUNT_KEYS:
        print(f"{key}={result.counts[key]}")
    print(f"reason_code={result.reason_code or 'PASSED'}")
    print(f"exit_code={result.exit_code}")
    if telemetry_report is None:
        telemetry_report = core_telemetry.build_efficiency_report(result.repo, result.pr_number)
    print()
    print("== Agent Efficiency Summary ==")
    print(f"telemetry_coverage_label={telemetry_report['coverage_label']}")
    print(f"telemetry_total_events={telemetry_report['total_events']}")
    print(f"telemetry_success_rate={telemetry_report['success_rate']:.1f}")
    print(f"telemetry_sources={telemetry_sources_summary(telemetry_report)}")
    print(f"telemetry_diagnostics={telemetry_diagnostics_summary(telemetry_report)}")
    if telemetry_report["inefficiency_flags"]:
        print("telemetry_inefficiency_flags=" + "; ".join(telemetry_report["inefficiency_flags"]))
    else:
        print("telemetry_inefficiency_flags=none")
    print(f"Efficiency report path: {telemetry_report['report_artifact']}")
    _emit_lifecycle_summary(lifecycle_report)
    if summary_path is not None:
        print(f"Audit summary path: {summary_path}")
        summary_sha256 = read_file_sha256(summary_path)
        print(f"Audit summary sha256: {summary_sha256}")
    print()
    print("== PR Completion Summary Guidance ==")
    print(
        build_completion_summary_guidance(
            result,
            telemetry_report,
            summary_path=summary_path,
            include_sha256=True,
            lifecycle_report=lifecycle_report,
        )
    )


def _emit_lifecycle_summary(lifecycle_report: dict[str, Any] | None) -> None:
    if lifecycle_report is None:
        return
    aggregates = lifecycle_report.get("aggregates") or {}
    diagnostics = _string_list(lifecycle_report.get("diagnostics"))
    print()
    print("== CR Lifecycle Summary ==")
    print(f"cr_metrics_status={lifecycle_report.get('status', 'UNKNOWN')}")
    print(f"cr_metrics_completeness={lifecycle_report.get('completeness', 'unknown')}")
    print(f"cr_metrics_eligible_items={aggregates.get('eligible_items', 0)}")
    print(f"cr_metrics_excluded_items={aggregates.get('excluded_items', 0)}")
    print(f"cr_metrics_diagnostic_count={len(diagnostics)}")
    print(f"cr_metrics_diagnostics={'; '.join(diagnostics) or 'none'}")
    print(f"CR lifecycle report path: {lifecycle_report.get('report_artifact', 'N/A')}")


def write_native_final_gate_artifacts(
    repo: str,
    pr_number: str,
    audit_id: str,
    result: core_gate.GateResult,
) -> tuple[Path, EfficiencyReportPayload]:
    paths = core_paths.SessionPaths(repo, pr_number)
    workspace = paths.workspace_dir
    timestamp = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    run_id = audit_id or "final-gate"
    summary_path = paths.audit_summary_file
    audit_path = paths.audit_log_file
    trace_path = workspace / "trace.jsonl"
    status = "ok" if result.passed else "failed"
    lifecycle_report: dict[str, Any] | None = None
    lifecycle_diagnostics: list[str] = []
    try:
        lifecycle_report = core_cr_metrics.build_cr_summary(
            repo,
            pr_number,
            gate_completed_at=timestamp if result.passed else None,
        )
    except Exception as exc:
        lifecycle_report = write_unavailable_lifecycle_report(
            workspace / "cr-metrics.json",
            repo=repo,
            pr_number=pr_number,
            error=exc,
        )
    summary_lines = [
        "# Audit Summary",
        "",
        f"- repo: {repo}",
        f"- pr: {pr_number}",
        f"- run_id: {run_id}",
        f"- final_gate_status: {status}",
        f"- reason_code: {result.reason_code or 'PASSED'}",
        f"- check_requirement: {result.check_requirement or 'none'}",
    ]
    summary_lines.extend(f"- {key}: {result.counts[key]}" for key in core_gate.COUNT_KEYS)
    dispositions = result.resolved_disposition_counts()
    summary_lines.extend(
        [
            "",
            "## Disposition Summary",
            *[f"- {key}: {dispositions[key]}" for key in core_gate.DISPOSITION_KEYS],
        ]
    )
    telemetry_report = core_telemetry.build_efficiency_report(repo, pr_number)
    summary_lines.extend(
        [
            "",
            "## Agent Efficiency Summary",
            f"- telemetry_coverage_label: {telemetry_report['coverage_label']}",
            f"- telemetry_total_events: {telemetry_report['total_events']}",
            f"- telemetry_success_rate: {telemetry_report['success_rate']:.1f}",
            f"- efficiency_report_path: {telemetry_report['report_artifact']}",
            f"- telemetry_sources: {telemetry_sources_summary(telemetry_report)}",
            f"- telemetry_diagnostics: {telemetry_diagnostics_summary(telemetry_report)}",
            f"- telemetry_inefficiency_flags: {', '.join(telemetry_report['inefficiency_flags']) if telemetry_report['inefficiency_flags'] else 'none'}",
        ]
    )
    summary_lines.extend(
        [
            "",
            "## CR Lifecycle Metrics",
            f"- cr_metrics_status: {lifecycle_report.get('status', 'SUCCESS') if lifecycle_report else 'UNAVAILABLE'}",
            f"- cr_metrics_path: {lifecycle_report.get('report_artifact') if lifecycle_report else 'unavailable'}",
            "- cr_metrics_diagnostics: "
            + (
                "; ".join([*lifecycle_diagnostics, *(lifecycle_report.get("diagnostics", []) if lifecycle_report else [])])
                or "none"
            ),
        ]
    )
    if result.failure_codes:
        summary_lines.extend(["", "## Failure Codes", *[f"- {code}" for code in result.failure_codes]])
    advisory_notes = result.advisory_notes()
    if advisory_notes:
        summary_lines.extend(["", "## Advisory Notes", *[f"- {note}" for note in advisory_notes]])
    guidance_md = build_completion_summary_guidance(
        result,
        telemetry_report,
        summary_path=summary_path,
        include_sha256=False,
        lifecycle_report=lifecycle_report,
    )
    summary_lines.extend(["", "## PR Completion Summary Guidance", guidance_md])
    summary_path.write_text("\n".join(summary_lines) + "\n", encoding="utf-8")
    summary_sha256 = read_file_sha256(summary_path)
    audit_entry = {
        "ts": timestamp,
        "run_id": run_id,
        "audit_id": run_id,
        "repo": repo,
        "pr": str(pr_number),
        "action": "final-gate",
        "status": status,
        "message": (
            "Gate passed with zero unresolved threads"
            if result.passed
            else f"Gate failed; {final_gate_failure_message(result)} remain"
        ),
        "details": {
            "counts": dict(result.counts),
            "disposition_counts": result.resolved_disposition_counts(),
            "failure_codes": list(result.failure_codes),
            "check_requirement": result.check_requirement,
            "summary_file": str(summary_path),
            "summary_sha256": summary_sha256,
            "efficiency_report": telemetry_report,
        },
    }
    trace_entry = {
        "ts": timestamp,
        "run_id": run_id,
        "repo": repo,
        "pr": str(pr_number),
        "event": "final_gate",
        "status": status,
        "reason_code": result.reason_code or "PASSED",
        "counts": dict(result.counts),
        "check_requirement": result.check_requirement,
        "telemetry_coverage_label": telemetry_report["coverage_label"],
        "efficiency_report_path": telemetry_report["report_artifact"],
    }
    for path, entry in ((audit_path, audit_entry), (trace_path, trace_entry)):
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, sort_keys=True) + "\n")
    return summary_path, telemetry_report


def telemetry_sources_summary(telemetry_report: EfficiencyReportPayload) -> str:
    sources = telemetry_report.get("sources")
    if not isinstance(sources, list) or not sources:
        return "none"
    rows: list[str] = []
    for source in sources:
        if not isinstance(source, dict):
            continue
        name = source.get("source", "unknown")
        source_type = source.get("source_type", "unknown")
        event_count = source.get("event_count", 0)
        coverage = source.get("coverage_status", "unknown")
        rows.append(f"{name} ({source_type}): {event_count} events, {coverage}")
    return "; ".join(rows) if rows else "none"


def telemetry_diagnostics_summary(telemetry_report: EfficiencyReportPayload) -> str:
    diagnostics = telemetry_report.get("diagnostics")
    if not isinstance(diagnostics, list) or not diagnostics:
        return "none"
    return "; ".join(str(diagnostic) for diagnostic in diagnostics)


def final_gate_failure_message(result: core_gate.GateResult) -> str:
    reasons: list[str] = []
    if result.counts["unresolved_remote_threads_count"]:
        reasons.append(f"{result.counts['unresolved_remote_threads_count']} unresolved thread(s)")
    if result.counts["blocking_local_items_count"]:
        reasons.append(f"{result.counts['blocking_local_items_count']} blocking item(s)")
    if result.counts["github_threads_missing_reply_count"]:
        reasons.append(f"{result.counts['github_threads_missing_reply_count']} GitHub thread(s) missing reply evidence")
    if result.counts["pending_current_login_review_count"]:
        reasons.append(f"{result.counts['pending_current_login_review_count']} pending review(s)")
    if result.counts["missing_validation_evidence_count"]:
        reasons.append(
            f"{result.counts['missing_validation_evidence_count']} local item(s) missing validation evidence"
        )
    if result.counts["pr_checks_not_green_count"]:
        reasons.append(f"{result.counts['pr_checks_not_green_count']} non-green PR check(s)")
    if result.counts["pr_checks_missing_count"]:
        reasons.append("no PR checks to satisfy the checks requirement")
    return " and ".join(reasons) or "gate checks reported failure"


ARCHIVE_BUSY_TIMEOUT_MS = 5_000
_RUNTIME_DATABASE = "runtime.sqlite3"


def archive_and_clean_workspace(repo: str, pr_number: str, audit_id: str) -> Path | None:
    """Archive the workspace and remove it, never copying a store mid-transaction.

    The runtime store is copied with SQLite's backup API while this process holds
    the write reservation, so the archive is a committed snapshot and no writer
    commits into a file that is about to be removed. A store another command is
    still writing is left in place; auto-clean is skipped rather than racing it.
    """
    workspace = session_store.workspace_dir(repo, pr_number)
    if not workspace.exists():
        return None
    database = workspace / _RUNTIME_DATABASE
    if not database.is_file():
        return _archive_files(repo, pr_number, audit_id, workspace, connection=None)
    connection = sqlite3.connect(database, timeout=ARCHIVE_BUSY_TIMEOUT_MS / 1_000, isolation_level=None)
    try:
        connection.execute(f"PRAGMA busy_timeout = {int(ARCHIVE_BUSY_TIMEOUT_MS)}")
        try:
            connection.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            print(f"Skipped auto-clean: the runtime store is still in use ({exc}).", file=sys.stderr)
            return None
        return _archive_files(repo, pr_number, audit_id, workspace, connection=connection)
    finally:
        if connection.in_transaction:
            connection.rollback()
        connection.close()


def _archive_files(
    repo: str,
    pr_number: str,
    audit_id: str,
    workspace: Path,
    *,
    connection: sqlite3.Connection | None,
) -> Path:
    archive_root = core_paths.state_dir() / "archive" / core_paths.normalize_repo(repo) / f"pr-{pr_number}"
    archive_root.mkdir(parents=True, exist_ok=True)
    base_name = audit_id or "final-gate"
    archive_target = archive_root / base_name
    suffix = 1
    while archive_target.exists():
        archive_target = archive_root / f"{base_name}-{suffix}"
        suffix += 1
    shutil.copytree(
        workspace,
        archive_target,
        ignore=shutil.ignore_patterns(_RUNTIME_DATABASE, f"{_RUNTIME_DATABASE}-*"),
    )
    if connection is not None:
        # ``connection`` holds the write reservation; a separate reader copies the
        # committed pages, which the reservation keeps stable until removal.
        source = sqlite3.connect(workspace / _RUNTIME_DATABASE)
        archived = sqlite3.connect(archive_target / _RUNTIME_DATABASE)
        try:
            source.backup(archived)
        finally:
            archived.close()
            source.close()
    shutil.rmtree(workspace, ignore_errors=True)
    print(f"Archived PR workspace: {archive_target}", file=sys.stderr)
    print(f"Auto-cleaned PR workspace: {workspace}", file=sys.stderr)
    return archive_target

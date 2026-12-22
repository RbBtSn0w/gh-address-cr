"""Validation-command normalization/telemetry and response-field validators.

Extracted from agent_protocol.py: this is the leaf cluster of the agent
protocol — parsing and validating individual response fields, with no
dependency on session/lease state beyond what callers pass in. Shared by
agent_protocol.py, workflow.py, workflow_matching.py, and commands/agent.py.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from typing import Any, Callable

from gh_address_cr.core.errors import WorkflowError
from gh_address_cr.core.severity import first_scene_item_severity
from gh_address_cr.core.utils import (
    normalize_optional_fix_reply_severity as _normalize_optional_fix_reply_severity,
)
from gh_address_cr.core.utils import (
    severity_override_note as _severity_override_note,
)
from gh_address_cr.core.validation_evidence import validation_result_is_success


def _canonical_timing_token(value: Any) -> str:
    if value is None:
        return ""
    try:
        numeric = float(value)
        if math.isfinite(numeric):
            return f"{numeric:.6f}"
    except (TypeError, ValueError):
        pass
    return str(value).strip()


def _validation_execution_id(
    cmd_label: str,
    cmd_name: str,
    val_cmd: dict[str, Any],
    *,
    commit_hash: str | None,
) -> str:
    payload = [
        cmd_label,
        _validation_command_fingerprint(cmd_name),
        str(val_cmd.get("result") or "").strip().lower(),
        _canonical_timing_token(val_cmd.get("duration")),
        _canonical_timing_token(val_cmd.get("start_time")),
        _canonical_timing_token(val_cmd.get("end_time")),
        str(commit_hash or "").strip().lower(),
    ]
    digest = hashlib.sha256(json.dumps(payload, separators=(",", ":")).encode("utf-8")).hexdigest()
    return f"val:{digest[:32]}"


def _validation_timing_bounds(val_cmd: dict[str, Any], now_fn: Callable[[], float]) -> tuple[float, float]:
    dur = val_cmd.get("duration")
    start = val_cmd.get("start_time")
    end = val_cmd.get("end_time")
    if start is not None and end is not None:
        return float(start), float(end)
    end_val = now_fn()
    if dur is not None:
        return end_val - float(dur), end_val
    return end_val, end_val


def _emit_validation_dedup_event(scope: str) -> None:
    """Emit a low-cardinality, privacy-safe dedup event on the current span (fail-open)."""
    try:
        from gh_address_cr.core import otel_semconv
        from gh_address_cr.otel_tracing import add_current_span_event

        add_current_span_event(
            otel_semconv.GH_ADDRESS_CR_TELEMETRY_VALIDATION_DEDUP_EVENT,
            {otel_semconv.GH_ADDRESS_CR_TELEMETRY_DEDUP_SCOPE: scope},
        )
    except Exception:
        return


def _resolve_command_label(cmd_name: Any, shlex_mod: Any, command_label_fn: Any, is_inline_env_fn: Any) -> str | None:
    if not isinstance(cmd_name, str):
        return None
    try:
        argv = shlex_mod.split(cmd_name)
    except ValueError:
        return None
    while argv and is_inline_env_fn(argv[0]):
        argv.pop(0)
    if not argv:
        return None
    return str(command_label_fn(argv))


def record_validation_command_telemetry(
    session: dict[str, Any],
    validation_cmds: Any,
    *,
    seen: set[str] | None = None,
    commit_hash: str | None = None,
) -> None:
    if not isinstance(validation_cmds, list):
        return
    try:
        import shlex
        import time

        from gh_address_cr.core.telemetry import SessionTelemetry
        from gh_address_cr.core.telemetry_safety import command_label, is_inline_env_assignment

        telemetry = SessionTelemetry.get_instance()
    except Exception:
        return

    seen_ids = seen if seen is not None else set()

    for val_cmd in normalize_validation_command_records(validation_cmds):
        try:
            cmd_name = val_cmd.get("command")
            cmd_label = _resolve_command_label(cmd_name, shlex, command_label, is_inline_env_assignment)
            if cmd_label is None or not isinstance(cmd_name, str):
                continue
            execution_id = _validation_execution_id(cmd_label, cmd_name, val_cmd, commit_hash=commit_hash)
            if execution_id in seen_ids:
                _emit_validation_dedup_event("batch")
                continue
            if telemetry.has_execution_id(execution_id):
                seen_ids.add(execution_id)
                _emit_validation_dedup_event("session")
                continue
            seen_ids.add(execution_id)

            exit_code = _validation_result_exit_code(val_cmd.get("result"))
            start_val, end_val = _validation_timing_bounds(val_cmd, time.time)
            telemetry.record(
                command=cmd_label,
                start_time=start_val,
                end_time=end_val,
                exit_code=exit_code,
                execution_id=execution_id,
            )
        except Exception:
            continue


def _validation_command_fingerprint(command: str) -> str:
    return hashlib.sha256(command.encode("utf-8", errors="replace")).hexdigest()


def _validation_result_exit_code(result: Any) -> int:
    return 0 if validation_result_is_success(result) else 1


def normalize_validation_command_records(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    commands: list[dict[str, Any]] = []
    for entry in value:
        if isinstance(entry, dict):
            command = str(entry.get("command") or "").strip()
            result = str(entry.get("result") or "").strip()
            summary = str(entry.get("summary") or "").strip()
            duration = entry.get("duration")
            start_time = entry.get("start_time")
            end_time = entry.get("end_time")
        else:
            raw = str(entry or "").strip()
            command, result, duration = split_validation_command_record(raw)
            summary = ""
            start_time = None
            end_time = None
        if not command or not result:
            continue
        row: dict[str, Any] = {"command": command, "result": result}
        if summary:
            row["summary"] = summary
        if duration is not None:
            row["duration"] = duration
        if start_time is not None:
            row["start_time"] = start_time
        if end_time is not None:
            row["end_time"] = end_time
        commands.append(row)
    return commands


_VALIDATION_DURATION_SUFFIX_RE = re.compile(r"@(\d+(?:\.\d+)?)(ms|s)$")


def _strip_validation_duration_suffix(value: str) -> tuple[str, float | None]:
    """Split a trailing ``@<n>ms``/``@<n>s`` timing suffix off a validation result token.

    Returns ``(token_without_suffix, duration_seconds_or_None)``. Durations are
    normalized to seconds to match the existing validation ``duration`` contract.
    """
    stripped = value.strip()
    match = _VALIDATION_DURATION_SUFFIX_RE.search(stripped)
    if match is None:
        return value, None
    number = float(match.group(1))
    seconds = number / 1000.0 if match.group(2) == "ms" else number
    return stripped[: match.start()], seconds


def split_validation_command_record(raw: str) -> tuple[str, str, float | None]:
    command, separator, result = raw.rpartition("=")
    result_token, duration = _strip_validation_duration_suffix(result)
    if not separator or not _looks_like_validation_result(result_token):
        return raw.strip(), "passed", None
    return command.strip(), result_token.strip(), duration


def _looks_like_validation_result(value: str) -> bool:
    normalized = value.strip().lower()
    if not normalized or any(char.isspace() for char in normalized):
        return False
    return normalized in {"pass", "passed", "success", "succeeded", "ok", "fail", "failed", "error", "skipped"}


def validate_requested_severity(
    value: Any,
    *,
    status: str,
    waiting_on: str,
    payload: dict[str, Any] | None = None,
) -> str | None:
    if value in (None, ""):
        return None
    normalized = _normalize_optional_fix_reply_severity(value)
    if normalized:
        return normalized
    raise WorkflowError(
        status=status,
        reason_code="INVALID_FIX_REPLY_SEVERITY",
        waiting_on=waiting_on,
        exit_code=2,
        message="Explicit severity override must be one of P0, P1, P2, P3, or P4.",
        payload=payload or {},
    )


def validate_severity_override_note(
    severity: str,
    item: dict[str, Any],
    note: str | None,
    *,
    status: str,
    waiting_on: str,
    payload: dict[str, Any] | None = None,
) -> None:
    first_scene_severity = first_scene_item_severity(item)
    if not first_scene_severity or first_scene_severity == severity:
        return
    if _severity_override_note(note):
        return
    raise WorkflowError(
        status=status,
        reason_code="SEVERITY_OVERRIDE_NOTE_REQUIRED",
        waiting_on=waiting_on,
        exit_code=2,
        message=(
            f"Explicit severity override {severity} conflicts with first-scene severity "
            f"{first_scene_severity}; add a severity note explaining the override."
        ),
        payload=payload or {},
    )

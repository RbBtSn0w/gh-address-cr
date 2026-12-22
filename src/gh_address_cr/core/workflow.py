from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from importlib import metadata, resources, util
from pathlib import Path
from typing import Any

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version

from gh_address_cr import (
    PROTOCOL_VERSION,
    SUPPORTED_PROTOCOL_VERSIONS,
    SUPPORTED_SKILL_CONTRACT_VERSIONS,
    __version__,
)
from gh_address_cr.core import agent_batch, agent_protocol, command_templates, protocol_codes
from gh_address_cr.core import session as session_store
from gh_address_cr.core.agent_protocol_submission import (
    load_response_json_object as _load_response_json_object,
)
from gh_address_cr.core.agent_protocol_validation import (
    normalize_validation_command_records as _normalize_validation_command_records,
)
from gh_address_cr.core.agent_protocol_validation import (
    validate_requested_severity as _validate_requested_severity,
)
from gh_address_cr.core.agent_protocol_validation import (
    validate_severity_override_note as _validate_severity_override_note,
)
from gh_address_cr.core.errors import WorkflowError
from gh_address_cr.core.github_thread_state import (
    GITHUB_THREAD_TERMINAL_STATES,
    is_resolved_github_thread,
    is_stale_or_outdated_github_thread,
    normalized_thread_state,
    returned_claimable_state,
)
from gh_address_cr.core.io import write_json_atomic
from gh_address_cr.core.local_item_state import LOCAL_TERMINAL_STATES as TERMINAL_LOCAL_VALIDATION_STATES
from gh_address_cr.core.severity import (
    review_priority_evidence,
)
from gh_address_cr.core.utils import (
    coerce_now as _coerce_now,
)
from gh_address_cr.core.utils import (
    format_timestamp as _format_timestamp,
)
from gh_address_cr.core.utils import (
    get_session_items as _items,
)
from gh_address_cr.core.utils import (
    json_ready as _json_ready,
)
from gh_address_cr.core.utils import (
    normalize_string_list as _normalize_string_list,
)
from gh_address_cr.core.utils import (
    publish_outcome_status as _publish_outcome_status,
)
from gh_address_cr.core.validation_evidence import validation_evidence_has_success
from gh_address_cr.evidence.ledger import EvidenceRecord

EVIDENCE_PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
FIX_ALL_PER_THREAD_EVIDENCE_REASON = "PER_THREAD_EVIDENCE_REQUIRED"
TRIVIAL_POSITIVE_MARKERS = (
    "typo",
    "spelling",
    "grammar",
    "documentation",
    "docs",
    "readme",
    "comment",
    "wording",
)
TRIVIAL_SENSITIVE_MARKERS = (
    "security",
    "unsafe",
    "auth",
    "token",
    "secret",
    "password",
    "permission",
    "api",
    "schema",
    "data loss",
    "concurrency",
    "race",
    "performance",
    "memory",
)


def _replace_session_with_evidence(
    repo: str,
    pr_number: str,
    session: dict[str, Any],
    record: EvidenceRecord,
    *,
    operation: str,
) -> None:
    persistence = session.get("persistence")
    expected_revision = persistence.get("revision") if isinstance(persistence, dict) else None

    def replace(current: dict[str, Any]) -> None:
        current.clear()
        current.update(session)

    session_store.transact_session(
        repo,
        pr_number,
        replace,
        operation=operation,
        expected_revision=expected_revision if isinstance(expected_revision, int) else None,
        evidence=[record.to_json()],
    )
TRIVIAL_POSITIVE_MARKER_RE = re.compile(
    r"(?<![A-Za-z0-9])("
    + "|".join(re.escape(marker).replace(r"\ ", r"\s+") for marker in TRIVIAL_POSITIVE_MARKERS)
    + r")(?![A-Za-z0-9])"
)
TRIVIAL_SENSITIVE_MARKER_RE = re.compile(
    r"(?<![A-Za-z0-9])("
    + "|".join(re.escape(marker).replace(r"\ ", r"\s+") for marker in TRIVIAL_SENSITIVE_MARKERS)
    + r")(?![A-Za-z0-9])"
)
RUNTIME_PACKAGE = "gh-address-cr"
RUNTIME_ENTRYPOINTS = ("gh-address-cr", "python3 -m gh_address_cr")
RUNTIME_COMPATIBILITY_EXIT = 5


def _runtime_compatibility_payload() -> dict[str, Any]:
    return {
        "runtime_package": RUNTIME_PACKAGE,
        "runtime_version": __version__,
        "required_protocol_version": PROTOCOL_VERSION,
        "supported_protocol_versions": list(SUPPORTED_PROTOCOL_VERSIONS),
        "supported_skill_contract_versions": list(SUPPORTED_SKILL_CONTRACT_VERSIONS),
        "entrypoints": list(RUNTIME_ENTRYPOINTS),
    }


def _incompatible_runtime(reason_code: str, message: str, **details: Any) -> dict[str, Any]:
    return {
        **_runtime_compatibility_payload(),
        **details,
        "status": "incompatible",
        "reason_code": reason_code,
        "waiting_on": "runtime_compatibility",
        "next_action": message,
        "remediation": {
            "summary": (
                "Upgrade gh-address-cr through the installation channel that installed this skill, "
                "then rerun the compatibility check."
            ),
            "command": "gh-address-cr adapter check-runtime",
        },
        "exit_code": RUNTIME_COMPATIBILITY_EXIT,
    }


def _load_runtime_requirements() -> dict[str, Any]:
    raw = resources.files("gh_address_cr").joinpath("runtime-requirements.json").read_text(encoding="utf-8")
    payload = json.loads(raw)
    if not isinstance(payload, dict):
        raise ValueError("runtime requirements must be a JSON object")
    return payload


def _require_string(payload: dict[str, Any], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{key} must be a non-empty string")
    return value.strip()


def _require_string_list(payload: dict[str, Any], key: str) -> list[str]:
    value = payload.get(key)
    if not isinstance(value, list) or not value or not all(isinstance(item, str) and item.strip() for item in value):
        raise ValueError(f"{key} must be a non-empty string array")
    return [item.strip() for item in value]


def _available_runtime_entrypoints() -> set[str]:
    available: set[str] = set()
    try:
        distribution = metadata.distribution(RUNTIME_PACKAGE)
    except metadata.PackageNotFoundError:
        distribution = None
    if distribution is not None and any(
        entrypoint.group == "console_scripts"
        and entrypoint.name == "gh-address-cr"
        and entrypoint.value == "gh_address_cr.__main__:main"
        for entrypoint in distribution.entry_points
    ):
        available.add("gh-address-cr")
    if util.find_spec("gh_address_cr.__main__") is not None:
        available.add("python3 -m gh_address_cr")
    return available


def runtime_compatibility() -> dict[str, Any]:
    try:
        requirements = _load_runtime_requirements()
        runtime_package = _require_string(requirements, "runtime_package")
        minimum_runtime_version = _require_string(requirements, "minimum_runtime_version")
        protocol_specifiers = _require_string_list(requirements, "supported_protocol_versions")
        skill_contract_version = _require_string(requirements, "skill_contract_version")
        required_entrypoints = _require_string_list(requirements, "required_entrypoints")
        minimum_version = Version(minimum_runtime_version)
        protocol_ranges = [SpecifierSet(specifier) for specifier in protocol_specifiers]
    except (OSError, json.JSONDecodeError, ValueError, InvalidSpecifier, InvalidVersion) as exc:
        return _incompatible_runtime(
            "RUNTIME_REQUIREMENTS_INVALID",
            "The packaged runtime requirements are missing or invalid.",
            diagnostics={"error_type": type(exc).__name__},
        )

    requirement_details = {
        "minimum_runtime_version": str(minimum_version),
        "required_protocol_ranges": protocol_specifiers,
        "required_skill_contract_version": skill_contract_version,
        "required_entrypoints": required_entrypoints,
    }
    if runtime_package != RUNTIME_PACKAGE:
        return _incompatible_runtime(
            "RUNTIME_REQUIREMENTS_INVALID",
            "The packaged runtime requirements identify a different runtime package.",
            **requirement_details,
        )

    try:
        runtime_version = Version(__version__)
    except InvalidVersion:
        return _incompatible_runtime(
            "RUNTIME_VERSION_INCOMPATIBLE",
            "The installed runtime version is not a valid release version.",
            **requirement_details,
        )
    # The release segment decides: a dev or pre-release build of the minimum
    # release (e.g. a PR preview stamped 3.16.0.devN+sha) carries its contract.
    if Version(runtime_version.base_version) < minimum_version:
        return _incompatible_runtime(
            "RUNTIME_VERSION_INCOMPATIBLE",
            f"Runtime {runtime_version} is older than the required {minimum_version} baseline.",
            **requirement_details,
        )

    if not any(Version(PROTOCOL_VERSION) in protocol_range for protocol_range in protocol_ranges):
        return _incompatible_runtime(
            "PROTOCOL_VERSION_INCOMPATIBLE",
            f"Protocol {PROTOCOL_VERSION} is outside the skill's required protocol range.",
            **requirement_details,
        )

    if skill_contract_version not in SUPPORTED_SKILL_CONTRACT_VERSIONS:
        return _incompatible_runtime(
            "SKILL_CONTRACT_INCOMPATIBLE",
            f"Skill contract {skill_contract_version} is not supported by this runtime.",
            **requirement_details,
        )

    missing_entrypoints = sorted(set(required_entrypoints).difference(_available_runtime_entrypoints()))
    if missing_entrypoints:
        return _incompatible_runtime(
            "RUNTIME_ENTRYPOINTS_INCOMPATIBLE",
            "The runtime does not provide every entrypoint required by the skill.",
            missing_entrypoints=missing_entrypoints,
            **requirement_details,
        )

    return {
        **_runtime_compatibility_payload(),
        **requirement_details,
        "status": "compatible",
        "reason_code": "RUNTIME_COMPATIBLE",
        "waiting_on": None,
        "remediation": None,
        "exit_code": 0,
    }


def fast_fix_from_batch_input(
    repo: str,
    pr_number: str,
    *,
    batch_path: str | Path,
    publish: bool = False,
    github_client: Any | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    batch = _load_response_json_object(
        batch_path,
        status=protocol_codes.FAST_FIX_ALL_REJECTED,
        missing_reason_code="BATCH_RESPONSE_FILE_NOT_FOUND",
        invalid_reason_code="INVALID_BATCH_RESPONSE_JSON",
        shape_reason_code="INVALID_BATCH_RESPONSE_SHAPE",
        shape_message="BatchActionResponse must be a JSON object.",
        payload_name="BatchActionResponse",
        waiting_on="batch_action_response",
    )
    _validate_fix_all_input_item_reply_evidence(batch)
    _validate_fix_all_input_stale_threads(repo, pr_number, batch)
    submitted = agent_batch.submit_batch_action_response(repo, pr_number, batch_path=batch_path, now=now)
    payload = {
        "status": "FAST_FIX_ALL_ACCEPTED",
        "repo": repo,
        "pr_number": str(pr_number),
        "submit": submitted,
        "accepted_count": int(submitted.get("accepted_count") or 0),
        "item_ids": submitted.get("item_ids") or [],
        "next_action": submitted["next_action"],
    }
    if publish:
        from gh_address_cr.core import publisher

        published = publisher.publish_github_thread_responses(
            repo,
            pr_number,
            github_client=github_client,
            agent_id="gh-address-cr-publisher",
            now=now,
        )
        payload["publish"] = published
        payload["status"] = _publish_outcome_status(
            "FAST_FIX_ALL", publish=True, published=published, item_ids=payload["item_ids"]
        )
        if payload["status"].endswith("_COMPLETE"):
            payload["next_action"] = "Accepted evidence was published. Rerun final-gate when all items are handled."
    return payload


def _validate_fix_all_input_item_reply_evidence(batch: dict[str, Any]) -> None:
    items = batch.get("items")
    if not isinstance(items, list) or not items:
        return
    missing: list[int] = []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        raw_fix_reply = item.get("fix_reply")
        fix_reply: dict[str, Any] = raw_fix_reply if isinstance(raw_fix_reply, dict) else {}
        item_summary = str(item.get("summary") or fix_reply.get("summary") or "").strip()
        item_why = str(item.get("why") or fix_reply.get("why") or "").strip()
        if not item_summary or not item_why:
            missing.append(index)
    if missing:
        raise WorkflowError(
            status=protocol_codes.FAST_FIX_ALL_REJECTED,
            reason_code="MISSING_FIX_ALL_ITEM_REPLY_EVIDENCE",
            waiting_on="batch_action_response",
            exit_code=2,
            message=(
                "agent resolve --input <batch-response.json> requires each batch item to supply "
                "item-level summary and why. "
                "Common fix_reply summary/why cannot stand in for per-thread reviewer-answer evidence."
            ),
            payload={"missing_item_indexes": missing},
        )


def _validate_fix_all_input_stale_threads(repo: str, pr_number: str, batch: dict[str, Any]) -> None:
    items = batch.get("items")
    if not isinstance(items, list) or not items:
        return

    requested_ids = {str(item.get("item_id") or "").strip() for item in items if isinstance(item, dict)}
    requested_ids.discard("")
    if not requested_ids:
        return

    session = session_store.load_session(repo, pr_number)
    stale_or_outdated = [
        item_id
        for item_id in sorted(requested_ids)
        if is_stale_or_outdated_github_thread(_items(session).get(item_id) or {})
    ]
    if not stale_or_outdated:
        return

    next_action = (
        f"Use `gh-address-cr agent resolve {repo} {pr_number} "
        "--disposition fix --commit <sha> --files <paths> --validation <cmd=passed> --why <why> --stale` "
        "for stale or outdated GitHub review threads."
    )
    raise WorkflowError(
        status=protocol_codes.FAST_FIX_ALL_REJECTED,
        reason_code=protocol_codes.STALE_THREADS_REQUIRE_RESOLVE_STALE,
        waiting_on="stale_resolution_input",
        exit_code=4,
        message=next_action,
        payload={"item_ids": stale_or_outdated},
    )


def record_evidence_profile(
    repo: str,
    pr_number: str,
    *,
    name: str,
    agent_id: str,
    commit_hash: str,
    files: list[str],
    validation_commands: list[dict[str, Any]],
    summary: str | None = None,
    why: str | None = None,
    test_command: str | None = None,
    test_result: str | None = None,
    severity: str | None = None,
    severity_note: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    profile_name = name.strip()
    if not profile_name or not EVIDENCE_PROFILE_NAME_RE.match(profile_name):
        raise WorkflowError(
            status=protocol_codes.EVIDENCE_PROFILE_REJECTED,
            reason_code="INVALID_EVIDENCE_PROFILE_NAME",
            waiting_on="evidence_profile",
            exit_code=2,
            message="Evidence profile names may contain only letters, numbers, dot, underscore, and dash.",
        )
    normalized_files = _normalize_string_list(files)
    if not normalized_files:
        raise WorkflowError(
            status=protocol_codes.EVIDENCE_PROFILE_REJECTED,
            reason_code="MISSING_EVIDENCE_PROFILE_FILES",
            waiting_on="evidence_profile",
            exit_code=2,
            message="Evidence profile requires at least one file.",
        )
    normalized_validation = _normalize_validation_command_records(validation_commands)
    if not normalized_validation:
        raise WorkflowError(
            status=protocol_codes.EVIDENCE_PROFILE_REJECTED,
            reason_code="MISSING_EVIDENCE_PROFILE_VALIDATION",
            waiting_on="evidence_profile",
            exit_code=2,
            message="Evidence profile requires at least one validation command.",
        )
    normalized_commit = commit_hash.strip()
    if not normalized_commit:
        raise WorkflowError(
            status=protocol_codes.EVIDENCE_PROFILE_REJECTED,
            reason_code="MISSING_EVIDENCE_PROFILE_COMMIT",
            waiting_on="evidence_profile",
            exit_code=2,
            message="Evidence profile requires a commit hash.",
        )

    session = session_store.load_session(repo, pr_number)
    timestamp = _format_timestamp(_coerce_now(now))
    fix_reply = {
        "commit_hash": normalized_commit,
        "files": normalized_files,
    }
    if summary and summary.strip():
        fix_reply["summary"] = summary.strip()
    if why and why.strip():
        fix_reply["why"] = why.strip()
    if test_command and test_command.strip():
        fix_reply["test_command"] = test_command.strip()
    if test_result and test_result.strip():
        fix_reply["test_result"] = test_result.strip()
    normalized_severity = _validate_requested_severity(
        severity,
        status=protocol_codes.EVIDENCE_PROFILE_REJECTED,
        waiting_on="evidence_profile",
    )
    if normalized_severity:
        fix_reply["severity"] = normalized_severity
    if severity_note and severity_note.strip():
        fix_reply["severity_note"] = severity_note.strip()

    profile = {
        "name": profile_name,
        "commit_hash": normalized_commit,
        "files": normalized_files,
        "validation_commands": normalized_validation,
        "fix_reply": fix_reply,
        "created_at": timestamp,
        "created_by": agent_id,
    }
    profiles = session.setdefault("evidence_profiles", {})
    if not isinstance(profiles, dict):
        raise WorkflowError(
            status="INVALID_SESSION",
            reason_code="INVALID_EVIDENCE_PROFILES_SHAPE",
            waiting_on="session",
            exit_code=5,
            message="Session evidence_profiles must be a JSON object.",
        )
    profiles[profile_name] = profile
    record = EvidenceRecord.new(
        session_id=str(session["session_id"]),
        item_id="",
        lease_id=None,
        agent_id=agent_id,
        role="fixer",
        event_type="evidence_profile_recorded",
        payload={"name": profile_name, "commit_hash": normalized_commit, "files": normalized_files},
        timestamp=timestamp,
    )
    _replace_session_with_evidence(repo, pr_number, session, record, operation="evidence_profile")
    return {
        "status": "EVIDENCE_PROFILE_RECORDED",
        "repo": repo,
        "pr_number": str(pr_number),
        "name": profile_name,
        "evidence_record_id": record.record_id,
        "profile": _json_ready(profile),
    }


def list_evidence_profiles(repo: str, pr_number: str) -> dict[str, Any]:
    session = session_store.load_session(repo, pr_number)
    raw_profiles = session.get("evidence_profiles")
    profiles: dict[str, Any] = raw_profiles if isinstance(raw_profiles, dict) else {}
    return {
        "status": "EVIDENCE_PROFILES_READY",
        "repo": repo,
        "pr_number": str(pr_number),
        "profiles": [_json_ready(profile) for _, profile in sorted(profiles.items()) if isinstance(profile, dict)],
    }


def record_reply_evidence(
    repo: str,
    pr_number: str,
    *,
    reply_url: str,
    author_login: str,
    thread_id: str | None = None,
    item_id: str | None = None,
    agent_id: str = "agent",
    now: datetime | None = None,
) -> dict[str, Any]:
    """Ingest reply evidence for a thread resolved out-of-band (issue #142).

    A reply posted directly through ``gh`` leaves no ledger footprint, so
    ``final-gate`` reports ``FINAL_GATE_MISSING_REPLY_EVIDENCE`` even though the
    thread is resolved on GitHub. This records the same ``reply_posted`` ledger
    event and session mutation the publisher would have written, so the gate can
    reconcile it. ``author_login`` must match the login that runs ``final-gate``
    (``viewer_login()``) for the evidence to count.
    """
    normalized_reply = (reply_url or "").strip()
    if not normalized_reply:
        raise WorkflowError(
            status="REPLY_EVIDENCE_REJECTED",
            reason_code="MISSING_REPLY_URL",
            waiting_on="reply_evidence",
            exit_code=2,
            message="agent evidence add --reply-url requires a non-empty URL.",
        )
    normalized_login = (author_login or "").strip()
    if not normalized_login:
        raise WorkflowError(
            status="REPLY_EVIDENCE_REJECTED",
            reason_code="MISSING_AUTHOR_LOGIN",
            waiting_on="reply_evidence",
            exit_code=2,
            message="agent evidence add --reply-url requires --author-login (or an authenticated gh login).",
        )

    resolved_item_id = (item_id or "").strip()
    thread_ref = (thread_id or "").strip()
    if not resolved_item_id:
        if not thread_ref:
            raise WorkflowError(
                status="REPLY_EVIDENCE_REJECTED",
                reason_code="MISSING_THREAD_REFERENCE",
                waiting_on="reply_evidence",
                exit_code=2,
                message="agent evidence add --reply-url requires --thread-id or --item-id.",
            )
        resolved_item_id = thread_ref if thread_ref.startswith("github-thread:") else f"github-thread:{thread_ref}"

    session = session_store.load_session(repo, pr_number)
    item = _items(session).get(resolved_item_id)
    if not isinstance(item, dict) or item.get("item_kind") != "github_thread":
        raise WorkflowError(
            status="REPLY_EVIDENCE_REJECTED",
            reason_code="UNKNOWN_GITHUB_THREAD",
            waiting_on="reply_evidence",
            exit_code=4,
            message=f"No github_thread item `{resolved_item_id}` exists in the session.",
        )

    timestamp = _format_timestamp(_coerce_now(now))
    payload_thread_id = str(item.get("thread_id") or thread_ref or resolved_item_id.removeprefix("github-thread:"))
    idempotency_key = f"reply_evidence:{resolved_item_id}:{normalized_reply}"
    record = EvidenceRecord.new(
        session_id=str(session["session_id"]),
        item_id=resolved_item_id,
        lease_id=None,
        agent_id=agent_id,
        role="fixer",
        event_type="reply_posted",
        payload={
            "thread_id": payload_thread_id,
            "reply_url": normalized_reply,
            "author_login": normalized_login,
            "idempotency_key": idempotency_key,
            "source": "manual_reconcile",
        },
        timestamp=timestamp,
    )
    item["reply_posted"] = True
    item["reply_url"] = normalized_reply
    item["reply_evidence"] = {"reply_url": normalized_reply, "author_login": normalized_login}
    _replace_session_with_evidence(repo, pr_number, session, record, operation="reply_evidence")
    return {
        "status": "REPLY_EVIDENCE_RECORDED",
        "repo": repo,
        "pr_number": str(pr_number),
        "item_id": resolved_item_id,
        "thread_id": payload_thread_id,
        "reply_url": normalized_reply,
        "author_login": normalized_login,
        "evidence_record_id": record.record_id,
    }


def record_validation_evidence(
    repo: str,
    pr_number: str,
    *,
    item_id: str | None = None,
    thread_id: str | None = None,
    commit_hash: str,
    files: list[str],
    validation_commands: list[dict[str, Any]],
    summary: str | None = None,
    why: str | None = None,
    agent_id: str = "agent",
    now: datetime | None = None,
    github_client: Any | None = None,
) -> dict[str, Any]:
    """Ingest validation evidence for a terminal review item.

    Symmetric to :func:`record_reply_evidence`. When a GitHub review thread is
    resolved outside the runtime (manual ``Resolve``, reviewer dismiss, or
    auto-outdated) after being classified ``fix``, the session has no
    item-level validation evidence, so ``final-gate``'s logic-validation keeps
    blocking with ``missing_required_evidence`` and no claim path exists to
    attach it (``agent resolve --stale`` returns ``NO_MATCHING_GITHUB_THREADS``
    once the thread is resolved). This records the same ``validation_evidence``
    the fix path would have written so the gate can reconcile it.

    Guarded so it cannot become a backdoor around normal resolution:
    - only terminal ``github_thread`` or ``local_finding`` items are eligible;
    - ``--commit``/``--files``/``--validation`` are all required; and
    - the validation result must be success-like (a failing verdict like
      ``cmd=failed`` is rejected, matching #117).
    """
    normalized_commit = (commit_hash or "").strip()
    if not normalized_commit:
        raise WorkflowError(
            status="VALIDATION_EVIDENCE_REJECTED",
            reason_code="MISSING_VALIDATION_COMMIT",
            waiting_on="validation_evidence",
            exit_code=2,
            message="agent evidence add --item-id requires --commit.",
        )
    normalized_files = _normalize_string_list(files)
    if not normalized_files:
        raise WorkflowError(
            status="VALIDATION_EVIDENCE_REJECTED",
            reason_code="MISSING_VALIDATION_FILES",
            waiting_on="validation_evidence",
            exit_code=2,
            message="agent evidence add --item-id requires --files.",
        )
    normalized_validation = _normalize_validation_command_records(validation_commands)
    if not normalized_validation:
        raise WorkflowError(
            status="VALIDATION_EVIDENCE_REJECTED",
            reason_code="MISSING_VALIDATION_COMMANDS",
            waiting_on="validation_evidence",
            exit_code=2,
            message="agent evidence add --item-id requires --validation.",
        )
    if not validation_evidence_has_success(normalized_validation):
        raise WorkflowError(
            status="VALIDATION_EVIDENCE_REJECTED",
            reason_code="VALIDATION_EVIDENCE_NOT_SUCCESS",
            waiting_on="validation_evidence",
            exit_code=2,
            message="agent evidence add --item-id requires a success-like validation result.",
        )

    resolved_item_id = (item_id or "").strip()
    thread_ref = (thread_id or "").strip()
    if not resolved_item_id:
        if not thread_ref:
            raise WorkflowError(
                status="VALIDATION_EVIDENCE_REJECTED",
                reason_code="MISSING_THREAD_REFERENCE",
                waiting_on="validation_evidence",
                exit_code=2,
                message="agent evidence add --item-id requires --thread-id or --item-id.",
            )
        resolved_item_id = thread_ref if thread_ref.startswith("github-thread:") else f"github-thread:{thread_ref}"

    session = session_store.load_session(repo, pr_number)
    item = _items(session).get(resolved_item_id)
    item_kind = str(item.get("item_kind") or "") if isinstance(item, dict) else ""
    if not isinstance(item, dict) or item_kind not in {"github_thread", "local_finding"}:
        reason_code = (
            "UNKNOWN_GITHUB_THREAD"
            if resolved_item_id.startswith("github-thread:")
            else "UNKNOWN_VALIDATION_ITEM"
        )
        raise WorkflowError(
            status="VALIDATION_EVIDENCE_REJECTED",
            reason_code=reason_code,
            waiting_on="validation_evidence",
            exit_code=4,
            message=f"No validation-eligible item `{resolved_item_id}` exists in the session.",
        )
    item_state = (
        normalized_thread_state(item)
        if item_kind == "github_thread"
        else str(item.get("state") or "").strip().lower()
    )
    terminal_states = GITHUB_THREAD_TERMINAL_STATES if item_kind == "github_thread" else TERMINAL_LOCAL_VALIDATION_STATES
    if item_state not in terminal_states:
        raise WorkflowError(
            status="VALIDATION_EVIDENCE_REJECTED",
            reason_code="THREAD_NOT_TERMINAL" if item_kind == "github_thread" else "ITEM_NOT_TERMINAL",
            waiting_on="validation_evidence",
            exit_code=4,
            message=(
                "Validation evidence reconcile is only for terminal review items; "
                f"`{resolved_item_id}` is not terminal. Use `agent resolve` for claimable items."
            ),
        )

    revision_binding = _current_stacked_revision_binding(
        repo,
        pr_number,
        session,
        github_client=github_client,
    )

    timestamp = _format_timestamp(_coerce_now(now))
    payload_thread_id = str(item.get("thread_id") or thread_ref or resolved_item_id.removeprefix("github-thread:"))
    idempotency_key = f"validation_evidence:{resolved_item_id}:{normalized_commit}"
    record = EvidenceRecord.new(
        session_id=str(session["session_id"]),
        item_id=resolved_item_id,
        lease_id=None,
        agent_id=agent_id,
        role="fixer",
        event_type="validation_evidence_recorded",
        payload={
            **({"thread_id": payload_thread_id} if item_kind == "github_thread" else {}),
            "commit_hash": normalized_commit,
            "files": normalized_files,
            "validation_commands": normalized_validation,
            "idempotency_key": idempotency_key,
            "source": "manual_reconcile",
            **({"revision_binding": revision_binding} if revision_binding is not None else {}),
        },
        timestamp=timestamp,
    )
    item["validation_evidence"] = normalized_validation
    if revision_binding is not None:
        item["revision_binding"] = revision_binding
    fix_reply = {"commit_hash": normalized_commit, "files": normalized_files}
    if summary and summary.strip():
        fix_reply["summary"] = summary.strip()
    if why and why.strip():
        fix_reply["why"] = why.strip()
    item["validation_reconcile"] = fix_reply
    _replace_session_with_evidence(repo, pr_number, session, record, operation="validation_evidence")
    return {
        "status": "VALIDATION_EVIDENCE_RECORDED",
        "repo": repo,
        "pr_number": str(pr_number),
        "item_id": resolved_item_id,
        "item_kind": item_kind,
        **({"thread_id": payload_thread_id} if item_kind == "github_thread" else {}),
        "commit_hash": normalized_commit,
        "files": normalized_files,
        "validation_commands": normalized_validation,
        "evidence_record_id": record.record_id,
        **({"revision_binding": revision_binding} if revision_binding is not None else {}),
    }


def _current_stacked_revision_binding(
    repo: str,
    pr_number: str,
    session: dict[str, Any],
    *,
    github_client: Any | None,
) -> dict[str, Any] | None:
    was_known_stacked = session_store.has_observed_stack_membership(session)
    if github_client is None:
        from gh_address_cr.github.client import GitHubClient

        github_client = GitHubClient()
    from gh_address_cr.core.runtime_kernel.stack import (
        StackContext,
        revision_binding_for_context,
        stack_diagnostic_payload,
    )

    try:
        current = github_client.get_stack_context(repo, str(pr_number))
    except Exception as exc:
        if not was_known_stacked:
            return None
        raise WorkflowError(
            status="VALIDATION_EVIDENCE_REJECTED",
            reason_code=protocol_codes.STACK_CONTEXT_UNAVAILABLE,
            waiting_on="stack_refresh",
            exit_code=5,
            message="Validation evidence was not recorded because stack context could not be refreshed.",
        ) from exc
    if not isinstance(current, StackContext):
        if not was_known_stacked:
            return None
        raise WorkflowError(
            status="VALIDATION_EVIDENCE_REJECTED",
            reason_code=protocol_codes.STACK_CONTEXT_UNAVAILABLE,
            waiting_on="stack_refresh",
            exit_code=5,
            message="Validation evidence was not recorded because current stack context is unavailable.",
        )
    session_store.cache_pull_request_context(session, current.to_dict())
    if current.availability == "invalid":
        raise WorkflowError(
            status="VALIDATION_EVIDENCE_REJECTED",
            reason_code=protocol_codes.STACK_CONTEXT_INVALID,
            waiting_on="stack_refresh",
            exit_code=5,
            message="Validation evidence was not recorded because current stack context is invalid.",
            payload=stack_diagnostic_payload(current),
        )
    if current.availability == "unavailable" and was_known_stacked:
        raise WorkflowError(
            status="VALIDATION_EVIDENCE_REJECTED",
            reason_code=protocol_codes.STACK_CONTEXT_UNAVAILABLE,
            waiting_on="stack_refresh",
            exit_code=5,
            message="Validation evidence was not recorded because current stack context is unavailable.",
            payload=stack_diagnostic_payload(current),
        )
    if current.availability != "present":
        return None
    return revision_binding_for_context(current)


def fast_fix_item(
    repo: str,
    pr_number: str,
    *,
    item_id: str,
    agent_id: str,
    commit_hash: str,
    files: list[str],
    validation_commands: list[dict[str, Any]],
    summary: str,
    why: str,
    severity: str | None = None,
    severity_note: str | None = None,
    review_priority: str | None = None,
    publish: bool = False,
    github_client: Any | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    normalized_severity, requested_priority_evidence = validate_fast_fix_inputs(
        repo,
        pr_number,
        item_id=item_id,
        files=files,
        validation_commands=validation_commands,
        commit_hash=commit_hash,
        summary=summary,
        why=why,
        severity=severity,
        severity_note=severity_note,
        review_priority=review_priority,
    )
    _assert_item_publishable(repo, pr_number, item_id=item_id, publish=publish)
    _assert_thread_not_resolved_remotely(repo, pr_number, item_id=item_id)
    classification = agent_protocol.record_classification(
        repo,
        pr_number,
        item_id=item_id,
        classification="fix",
        agent_id=agent_id,
        note=why,
    )
    with agent_protocol.claimed_fixer_lease(
        repo,
        pr_number,
        item_id=item_id,
        agent_id=agent_id,
        now=now,
        github_client=github_client,
    ) as requested:
        _attach_review_priority_evidence(
            repo, pr_number, item_id=item_id, review_priority_evidence=requested_priority_evidence
        )
        response_path, response = _build_fast_fix_response(
            repo,
            pr_number,
            requested=requested,
            item_id=item_id,
            agent_id=agent_id,
            summary=summary,
            why=why,
            commit_hash=commit_hash,
            files=files,
            validation_commands=validation_commands,
            normalized_severity=normalized_severity,
            severity_note=severity_note,
        )
        submitted = agent_protocol.submit_action_response(
            repo,
            pr_number,
            response_path=response_path,
            now=now,
            publish=publish,
            github_client=github_client,
        )

    return {
        "status": _publish_outcome_status(
            "FAST_FIX", publish=publish, published=submitted.get("publish"), item_ids=[item_id]
        ),
        "repo": repo,
        "pr_number": str(pr_number),
        "item_id": item_id,
        "classification": classification,
        "request_path": requested["request_path"],
        "response_path": str(response_path),
        "submit": submitted,
        "next_action": submitted["next_action"],
    }


def validate_fast_fix_inputs(
    repo: str,
    pr_number: str,
    *,
    item_id: str,
    files: list[str],
    validation_commands: list[dict[str, Any]],
    commit_hash: str,
    summary: str,
    why: str,
    severity: str | None,
    severity_note: str | None,
    review_priority: str | None,
) -> tuple[str | None, dict[str, Any] | None]:
    normalized_files = _normalize_string_list(files)
    normalized_validation = _normalize_validation_command_records(validation_commands)
    if not normalized_files:
        raise WorkflowError(
            status=protocol_codes.FAST_FIX_REJECTED,
            reason_code="MISSING_FILES",
            waiting_on="fast_fix_input",
            exit_code=2,
            message="agent resolve requires --files or --file.",
            payload={"item_id": item_id},
        )
    if not normalized_validation:
        raise WorkflowError(
            status=protocol_codes.FAST_FIX_REJECTED,
            reason_code="MISSING_VALIDATION_COMMANDS",
            waiting_on="fast_fix_input",
            exit_code=2,
            message="agent resolve requires --validation.",
            payload={"item_id": item_id},
        )
    if not commit_hash.strip():
        raise WorkflowError(
            status=protocol_codes.FAST_FIX_REJECTED,
            reason_code=protocol_codes.MISSING_FIX_REPLY_COMMIT_HASH,
            waiting_on="fast_fix_input",
            exit_code=2,
            message="agent resolve requires --commit for GitHub thread replies.",
            payload={"item_id": item_id},
        )
    if not summary.strip() or not why.strip():
        raise WorkflowError(
            status=protocol_codes.FAST_FIX_REJECTED,
            reason_code="MISSING_SUMMARY_OR_WHY",
            waiting_on="fast_fix_input",
            exit_code=2,
            message="agent resolve requires --summary and --why.",
            payload={"item_id": item_id},
        )
    normalized_severity = _validate_requested_severity(
        severity,
        status=protocol_codes.FAST_FIX_REJECTED,
        waiting_on="fast_fix_input",
        payload={"item_id": item_id},
    )
    if normalized_severity:
        session = session_store.load_session(repo, pr_number)
        item = _items(session).get(item_id)
        if isinstance(item, dict):
            _validate_severity_override_note(
                normalized_severity,
                item,
                severity_note,
                status=protocol_codes.FAST_FIX_REJECTED,
                waiting_on="fast_fix_input",
                payload={"item_id": item_id},
            )
    requested_priority_evidence = review_priority_evidence(
        review_priority,
        source="agent_fix",
        raw_marker=review_priority,
    )
    if review_priority and requested_priority_evidence is None:
        raise WorkflowError(
            status=protocol_codes.FAST_FIX_REJECTED,
            reason_code="INVALID_REVIEW_PRIORITY",
            waiting_on="fast_fix_input",
            exit_code=2,
            message="agent resolve --review-priority must be high, medium, or low.",
            payload={"item_id": item_id},
        )
    return normalized_severity, requested_priority_evidence


def _attach_review_priority_evidence(
    repo: str,
    pr_number: str,
    *,
    item_id: str,
    review_priority_evidence: dict[str, Any] | None,
) -> None:
    if not review_priority_evidence:
        return
    session = session_store.load_session(repo, pr_number)
    item = _items(session).get(item_id)
    if isinstance(item, dict):
        item["review_priority_evidence"] = review_priority_evidence
        session_store.save_session(repo, pr_number, session)


def _build_fast_fix_response(
    repo: str,
    pr_number: str,
    *,
    requested: dict[str, Any],
    item_id: str,
    agent_id: str,
    summary: str,
    why: str,
    commit_hash: str,
    files: list[str],
    validation_commands: list[dict[str, Any]],
    normalized_severity: str | None,
    severity_note: str | None,
) -> tuple[Path, dict[str, Any]]:
    normalized_files = _normalize_string_list(files)
    normalized_validation = _normalize_validation_command_records(validation_commands)
    request = json.loads(Path(requested["request_path"]).read_text(encoding="utf-8"))
    response_path = session_store.workspace_dir(repo, pr_number) / f"fast-fix-response-{request['request_id']}.json"
    fix_reply = {
        "summary": summary,
        "why": why,
        "commit_hash": commit_hash.strip(),
        "files": normalized_files,
    }
    if normalized_severity:
        fix_reply["severity"] = normalized_severity
    if severity_note and severity_note.strip():
        fix_reply["severity_note"] = severity_note.strip()
    response = {
        "schema_version": PROTOCOL_VERSION,
        "request_id": request["request_id"],
        "lease_id": request["lease_id"],
        "agent_id": agent_id,
        "item_id": item_id,
        "resolution": "fix",
        "note": summary,
        "files": normalized_files,
        "validation_commands": normalized_validation,
        "fix_reply": fix_reply,
    }
    write_json_atomic(response_path, response)
    return response_path, response


def _assert_item_publishable(repo: str, pr_number: str, *, item_id: str, publish: bool) -> None:
    """Reject an unpublishable `--publish` target before any state is mutated.

    Publishing only covers GitHub review threads. `submit_action_response` checks
    the same thing, but only once the fixer lease exists, so the rejection arrives
    after `issue_action_request` has already claimed and marked the item (#273).
    Checking here keeps a doomed `--publish` free of any lease churn instead of
    relying on a rollback to undo it.
    """
    if not publish:
        return
    item = _items(session_store.load_session(repo, pr_number)).get(item_id)
    if isinstance(item, dict) and item.get("item_kind") != "github_thread":
        raise WorkflowError(
            status=protocol_codes.ACTION_REJECTED,
            reason_code="PUBLISH_UNSUPPORTED_RESPONSE",
            waiting_on="action_response",
            exit_code=5,
            message="--publish is only supported for GitHub review-thread responses.",
            payload={"item_id": item_id},
        )


def _assert_thread_not_resolved_remotely(repo: str, pr_number: str, *, item_id: str) -> None:
    """Reject a fix for a thread already resolved on GitHub before classifying it.

    The claim that follows would fail with NO_ELIGIBLE_ITEM, but only after
    `record_classification` had stored `decision: fix`, which then made final-gate
    demand validation evidence for a thread nobody could claim (app-store-creative#8).
    """
    item = _items(session_store.load_session(repo, pr_number)).get(item_id)
    if not isinstance(item, dict) or item.get("item_kind") != "github_thread" or not is_resolved_github_thread(item):
        return
    reply = command_templates.resolve_closed_fix(repo, pr_number, item_id)
    explain = command_templates.resolve_closed_clarify(repo, pr_number, item_id)
    raise WorkflowError(
        status=protocol_codes.FAST_FIX_REJECTED,
        reason_code="THREAD_ALREADY_RESOLVED",
        waiting_on="reply_evidence",
        exit_code=4,
        message=(
            f"{item_id} is already resolved on GitHub, so it cannot be claimed; no classification was recorded. "
            f"Let the runtime reply on it with `{reply}`, or `{explain}` when no code change was made, then "
            f"rerun `gh-address-cr final-gate {repo} {pr_number}`."
        ),
        payload={"item_id": item_id},
    )


def reopen_resolved_thread_for_reply(repo: str, pr_number: str, *, item_id: str) -> None:
    """Make a thread resolved on GitHub without our reply claimable again (Spec 039 Q2).

    Only the threads final-gate blocks on qualify: resolved remotely, no reply
    evidence, and seen by this session before they were resolved. The caller must
    publish in the same command; otherwise the next refresh closes the item again
    from the remote state and the accepted reply would never be posted. If that
    happens anyway, the same refresh restores the closed state, so nothing is lost.
    """

    def reopen(session: dict[str, Any]) -> None:
        item = _items(session).get(item_id)
        if not isinstance(item, dict) or item.get("item_kind") != "github_thread":
            raise WorkflowError(
                status=protocol_codes.FAST_FIX_REJECTED,
                reason_code="ITEM_NOT_FOUND",
                waiting_on="work_item",
                exit_code=5,
                message=f"--closed needs a GitHub review thread; {item_id} is not one.",
                payload={"item_id": item_id},
            )
        if not is_resolved_github_thread(item):
            raise WorkflowError(
                status=protocol_codes.FAST_FIX_REJECTED,
                reason_code="THREAD_NOT_RESOLVED",
                waiting_on="work_item",
                exit_code=2,
                message=f"{item_id} is not resolved on GitHub; run `agent resolve` without --closed.",
                payload={"item_id": item_id},
            )
        if isinstance(item.get("reply_evidence"), dict) or item.get("historical_remote_only"):
            raise WorkflowError(
                status=protocol_codes.FAST_FIX_REJECTED,
                reason_code="CLOSED_THREAD_NEEDS_NO_REPLY",
                waiting_on="work_item",
                exit_code=2,
                message=(
                    f"{item_id} already has reply evidence or was resolved before this session saw it; "
                    "final-gate does not require a reply."
                ),
                payload={"item_id": item_id},
            )
        state, status = returned_claimable_state(item)
        item.pop("isResolved", None)
        item.pop("is_resolved", None)
        item.update(
            {
                "state": state,
                "status": status,
                "blocking": True,
                "handled": False,
                "reopened_for_reply_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
            }
        )

    session_store.transact_session(repo, pr_number, reopen, operation="reopen_resolved_thread_for_reply")
    from gh_address_cr.otel_tracing import add_current_span_event

    add_current_span_event(
        "gh_address_cr.thread.reopened_for_reply",
        {"gh_address_cr.item.kind": "github_thread", "gh_address_cr.agent.role": "fixer"},
    )


def validate_decline_input(*, item_id: str, resolution: str, why: str | None) -> None:
    """Input checks for a decline, run before any state changes (also ahead of --closed reopening)."""
    if resolution not in {"reject", "clarify", "defer"}:
        raise WorkflowError(
            status=protocol_codes.FAST_FIX_REJECTED,
            reason_code="UNSUPPORTED_DECLINE_RESOLUTION",
            waiting_on="decline_input",
            exit_code=2,
            message=f"agent resolve {item_id}: expected reject, clarify, or defer; got {resolution!r}.",
            payload={"item_id": item_id},
        )
    if not why or not why.strip():
        raise WorkflowError(
            status=protocol_codes.FAST_FIX_REJECTED,
            reason_code="MISSING_RESOLVE_ARGS",
            waiting_on="decline_input",
            exit_code=2,
            message=f"agent resolve {item_id} requires --why to {resolution} a thread.",
            payload={"item_id": item_id},
        )


def decline_item(
    repo: str,
    pr_number: str,
    *,
    item_id: str,
    agent_id: str,
    resolution: str,
    why: str,
    publish: bool = False,
    github_client: Any | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Handle a non-fix resolution for one review-thread item with a reason.

    Composes the same primitives as `fast_fix_item` — `record_classification`
    -> `issue_action_request` -> `submit_action_response` — so single-item
    decline inherits identical lease-ownership and final-gate guarantees
    (spec 029 FR-002/FR-009). No new algorithm.
    """
    validate_decline_input(item_id=item_id, resolution=resolution, why=why)
    _assert_item_publishable(repo, pr_number, item_id=item_id, publish=publish)
    classification = agent_protocol.record_classification(
        repo,
        pr_number,
        item_id=item_id,
        classification=resolution,
        agent_id=agent_id,
        note=why,
    )
    with agent_protocol.claimed_fixer_lease(
        repo,
        pr_number,
        item_id=item_id,
        agent_id=agent_id,
        now=now,
        github_client=github_client,
    ) as requested:
        request = json.loads(Path(requested["request_path"]).read_text(encoding="utf-8"))
        response_path = session_store.workspace_dir(repo, pr_number) / f"decline-response-{request['request_id']}.json"
        response = {
            "schema_version": PROTOCOL_VERSION,
            "request_id": request["request_id"],
            "lease_id": request["lease_id"],
            "agent_id": agent_id,
            "item_id": item_id,
            "resolution": resolution,
            "note": why,
            "reply_markdown": why,
        }
        write_json_atomic(response_path, response)
        submitted = agent_protocol.submit_action_response(
            repo,
            pr_number,
            response_path=response_path,
            now=now,
            github_client=github_client,
        )
    result = {
        "status": "DECLINE_ACCEPTED",
        "repo": repo,
        "pr_number": str(pr_number),
        "item_id": item_id,
        "classification": classification,
        "request_path": requested["request_path"],
        "response_path": str(response_path),
        "submit": submitted,
        "next_action": submitted["next_action"],
    }
    if publish:
        # submit_action_response's --publish shortcut is fix-only; publish the
        # accepted decline through the publisher directly, as the files path does.
        from gh_address_cr.core import publisher

        published = publisher.publish_github_thread_responses(
            repo,
            pr_number,
            github_client=github_client,
            agent_id="gh-address-cr-publisher",
            now=now,
        )
        submitted["publish"] = published
        if _publish_outcome_status("DECLINE", publish=True, published=published, item_ids=[item_id]).endswith(
            "_COMPLETE"
        ):
            # Mirror what submit_action_response writes on its own --publish path:
            # a caller reading the nested `submit` object must not still be told to
            # run `agent publish` after the reply was already posted.
            published_next_action = "Accepted evidence was published. Rerun final-gate when all items are handled."
            submitted["next_action"] = published_next_action
            result["status"] = "DECLINE_COMPLETE"
            result["next_action"] = published_next_action
    return result


def trivial_fix_item(
    repo: str,
    pr_number: str,
    *,
    item_id: str,
    agent_id: str,
    commit_hash: str,
    files: list[str],
    validation_commands: list[dict[str, Any]],
    summary: str,
    why: str,
    publish: bool = False,
    github_client: Any | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    session = session_store.load_session(repo, pr_number)
    item = _items(session).get(item_id)
    eligible, reason = _trivial_thread_eligibility(item)
    if not eligible:
        raise WorkflowError(
            status="TRIVIAL_FIX_REJECTED",
            reason_code="TRIVIAL_THREAD_NOT_ELIGIBLE",
            waiting_on="trivial_fix_input",
            exit_code=2,
            message=reason,
            payload={"item_id": item_id},
        )
    result = fast_fix_item(
        repo,
        pr_number,
        item_id=item_id,
        agent_id=agent_id,
        commit_hash=commit_hash,
        files=files,
        validation_commands=validation_commands,
        summary=summary,
        why=why,
        publish=publish,
        github_client=github_client,
        now=now,
    )
    result["status"] = _publish_outcome_status(
        "TRIVIAL_FIX", publish=publish, published=result["submit"].get("publish"), item_ids=[item_id]
    )
    result["trivial_eligibility"] = "docs_or_typo"
    return result


def _trivial_thread_eligibility(item: dict[str, Any] | None) -> tuple[bool, str]:
    if not isinstance(item, dict):
        return False, "Trivial fast path requires an existing review-thread item."
    if item.get("item_kind") != "github_thread":
        return False, "Trivial fast path only handles GitHub review threads."
    text = " ".join(str(item.get(key) or "") for key in ("title", "body", "first_body", "path")).lower()
    if TRIVIAL_SENSITIVE_MARKER_RE.search(text):
        return False, "Thread contains non-trivial or sensitive review markers."
    path = str(item.get("path") or "").lower()
    path_trivial = path.endswith(".md") or path.startswith("docs/") or path in {"readme", "readme.md"}
    text_trivial = bool(TRIVIAL_POSITIVE_MARKER_RE.search(text))
    if not (path_trivial or text_trivial):
        return False, "Thread does not look like a documentation or typo-only concern."
    return True, "Thread is eligible for documentation or typo fast path."
THREAD_ALIAS_RE = re.compile(r"^T(\d+)$")


def resolve_thread_alias(repo: str, pr_number: str, token: str | None) -> str | None:
    """Map a lean-output thread alias (``T1``..``Tn``) to its canonical ``item_id``.

    Aliases are assigned in sorted ``github_thread`` item-id order, matching the
    ``--lean`` thread rows, so they stay stable for a session as long as the thread
    set is unchanged. A non-alias token is returned unchanged (no session load), and
    an alias outside the current range raises so a stale handle is never mis-resolved.
    """
    match = THREAD_ALIAS_RE.match(str(token or "").strip())
    if not match:
        return token
    index = int(match.group(1))
    session = session_store.load_session(repo, pr_number)
    thread_ids = [
        str(item.get("item_id") or item_id)
        for item_id, item in sorted(_items(session).items())
        if isinstance(item, dict) and item.get("item_kind") == "github_thread"
    ]
    if 1 <= index <= len(thread_ids):
        return thread_ids[index - 1]
    raise WorkflowError(
        status=protocol_codes.FAST_FIX_REJECTED,
        reason_code="THREAD_ALIAS_NOT_FOUND",
        waiting_on="work_item",
        exit_code=2,
        message=(
            f"Thread alias {token} does not match any current thread; "
            "re-run `address --lean` to refresh the T1..Tn aliases."
        ),
    )

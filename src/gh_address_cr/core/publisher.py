from __future__ import annotations

import hashlib
import subprocess
import time
from datetime import datetime
from functools import cache, partial
from typing import Any, Callable

from gh_address_cr.core import command_templates, protocol_codes, side_effect_outbox
from gh_address_cr.core import session as session_store
from gh_address_cr.core.commit_membership import commit_in_pr
from gh_address_cr.core.errors import WorkflowError
from gh_address_cr.core.parallel_reads import gather_reads
from gh_address_cr.core.primary_action import project_context_summary
from gh_address_cr.core.reply_templates import REPLY_ATTRIBUTION
from gh_address_cr.core.reply_templates import (
    clarify_reply as render_clarify_reply,
)
from gh_address_cr.core.reply_templates import (
    defer_reply as render_defer_reply,
)
from gh_address_cr.core.reply_templates import (
    fix_reply as render_fix_reply,
)
from gh_address_cr.core.reply_templates import (
    reject_reply as render_reject_reply,
)
from gh_address_cr.core.runtime_kernel.stack import StackContext, compare_revision_binding, stack_diagnostic_payload
from gh_address_cr.core.severity import (
    review_priority_for_publish,
)
from gh_address_cr.core.side_effect_outbox import reconcile_side_effect_no_effect
from gh_address_cr.core.utils import (
    coerce_now as _coerce_now,
)
from gh_address_cr.core.utils import (
    fix_reply_severity_for_publish as _fix_reply_severity_for_publish,
)
from gh_address_cr.core.utils import (
    format_timestamp as _format_timestamp,
)
from gh_address_cr.core.utils import (
    get_session_items as _items,
)
from gh_address_cr.core.utils import (
    get_session_ledger as _ledger,
)
from gh_address_cr.core.utils import (
    normalize_string_list as _normalize_string_list,
)
from gh_address_cr.core.utils import (
    normalize_validation_commands as _normalize_validation_commands,
)
from gh_address_cr.evidence.ledger import EvidenceLedger, SideEffectAttempt
from gh_address_cr.github.client import GitHubClient
from gh_address_cr.github.diagnostics import github_waiting_on
from gh_address_cr.github.errors import GitHubAuthError, GitHubError, GitHubRequestNotSent


def _build_publish_plans(
    session: dict[str, Any],
    ledger: Any,
    publish_items: list[tuple[str, dict[str, Any]]],
    repo: str,
    pr_number: str,
    agent_id: str,
    client: Any,
) -> list[dict[str, Any]]:
    default_commit_hash = None

    def default_commit(item_id: str) -> str:
        nonlocal default_commit_hash
        if default_commit_hash is None:
            default_commit_hash = _default_commit_hash_for_publish(session)
            _require_fallback_commit_in_pr(session, ledger, item_id, agent_id, repo, pr_number, client, default_commit_hash)
        return default_commit_hash

    plans: list[dict[str, Any]] = []
    for item_id, item in publish_items:
        response = item.get("accepted_response")
        if not isinstance(response, dict):
            _record_publish_blocked(session, ledger, item_id, agent_id, "MISSING_ACCEPTED_RESPONSE")
            session_store.save_session(repo, pr_number, session)
            raise WorkflowError(
                status=protocol_codes.PUBLISH_BLOCKED,
                reason_code="MISSING_ACCEPTED_RESPONSE",
                waiting_on="action_response",
                exit_code=5,
                message=f"Publish-ready item has no accepted response: {item_id}",
                payload={"item_id": item_id},
            )
        thread_id = _github_thread_id(item_id, item)
        if not thread_id:
            _record_publish_blocked(session, ledger, item_id, agent_id, "MISSING_THREAD_ID")
            session_store.save_session(repo, pr_number, session)
            raise WorkflowError(
                status=protocol_codes.PUBLISH_BLOCKED,
                reason_code="MISSING_THREAD_ID",
                waiting_on="github_thread",
                exit_code=5,
                message=f"Publish-ready item has no GitHub thread id: {item_id}",
                payload={"item_id": item_id},
            )
        render = cache(partial(_render_planned_reply, session, ledger, item_id, item, response, agent_id, default_commit))
        prior = side_effect_outbox.side_effect_state(
            session, effect_type="github_reply", idempotency_key=_side_effect_key(session, item_id, "github_reply")
        )
        replay = prior is not None and (
            prior["status"] == "succeeded" or prior["owner_alive"] or side_effect_outbox.reply_needs_reconciliation(prior)
        )
        # Validate fresh plans before the first mutation in the batch. Recovery
        # uses the original attempt and needs a new body only for a proven retry.
        if not replay:
            render()
        plans.append({"item_id": item_id, "item": item, "thread_id": thread_id, "render_reply": render})
    return plans


def _render_planned_reply(
    session: dict[str, Any], ledger: EvidenceLedger, item_id: str, item: dict[str, Any],
    response: dict[str, Any], agent_id: str, default_commit: Callable[[str], str],
) -> str:
    fallback = ""
    fix = response.get("fix_reply")
    if isinstance(fix, dict) and not str(fix.get("commit_hash") or "").strip() and not _item_commit_hash(item):
        fallback = default_commit(item_id)
    hydrated = _hydrate_publish_response(session, item, response, default_commit_hash=fallback)
    body, error = publish_reply_body(item, hydrated)
    if body:
        return body
    reason = error or protocol_codes.MISSING_PUBLISH_REPLY
    _record_publish_blocked(session, ledger, item_id, agent_id, reason)
    session_store.save_session(session["repo"], str(session["pr_number"]), session)
    raise WorkflowError(
        status=protocol_codes.PUBLISH_BLOCKED, reason_code=reason, waiting_on="reply_evidence", exit_code=5,
        message=f"Publish-ready item has no valid GitHub reply body: {item_id}", payload={"item_id": item_id},
    )


def _execute_single_publish_plan(
    plan: dict[str, Any],
    repo: str,
    pr_number: str,
    session: dict[str, Any],
    ledger: Any,
    client: Any,
    publisher_login: str,
    agent_id: str,
    timestamp: str,
) -> str:
    item_id = str(plan["item_id"])
    item = plan["item"]
    thread_id = str(plan["thread_id"])
    lease_id = item.get("active_lease_id")
    reply_url = item.get("reply_url") if item.get("reply_posted") else None
    reply_key = _side_effect_key(session, item_id, "github_reply")
    resolve_key = _side_effect_key(session, item_id, "github_resolve")
    reply_state = side_effect_outbox.side_effect_state(
        session, effect_type="github_reply", idempotency_key=reply_key
    )
    if reply_state is not None and reply_state["status"] == "succeeded" and reply_state["external_result_reference"]:
        reply_url = str(reply_state["external_result_reference"])
    if reply_state is not None and reply_state["owner_alive"]:
        raise side_effect_outbox.side_effect_in_progress(session, effect_type="github_reply")
    if reply_state is not None and side_effect_outbox.reply_needs_reconciliation(reply_state):
        thread = _read_thread_for_reconciliation(client, repo, str(pr_number), thread_id)
        expected_digest = _sent_reply_digest(ledger, item_id, reply_key)
        reply_url = None  # A refreshed session may contain an unrelated viewer comment.
        reconciled_url = _matching_reply_url(thread, publisher_login, expected_digest) or _manual_reply_after_attempt(
            ledger, item_id, reply_key, publisher_login
        )
        if reconciled_url is None:
            # The narrow latest-comment match found nothing. That alone doesn't tell us
            # whether the crash happened before post_reply() ever ran (safe to retry)
            # or after it succeeded but the reply is no longer the latest comment
            # (ambiguous). Check the broader viewer-reply signal before blocking.
            if reply_state["status"] != "unknown" or not _publisher_never_replied(thread):
                _record_publish_blocked(session, ledger, item_id, agent_id, protocol_codes.PUBLISH_RECONCILE_REQUIRED)
                session_store.save_session(repo, pr_number, session)
                raise WorkflowError(
                    status=protocol_codes.PUBLISH_BLOCKED,
                    reason_code=protocol_codes.PUBLISH_RECONCILE_REQUIRED,
                    waiting_on="reply_reconciliation",
                    exit_code=5,
                    message=(
                        f"A prior publish attempt for {item_id} may have posted a reply before the "
                        "process was interrupted, and it could not be automatically matched against "
                        "the thread's latest comment. Inspect the thread and, if a reply is already "
                        "there, record it with `"
                        + command_templates.evidence_add_reply(repo, str(pr_number), item_id=item_id)
                        + "` before retrying."
                    ),
                    payload={"item_id": item_id},
                )
            plan["render_reply"]()
            reconcile_side_effect_no_effect(
                session,
                effect_type="github_reply",
                idempotency_key=reply_key,
            )
            # Nothing was ever posted, so falling through to the normal post-reply path
            # below (which re-records a fresh in_flight attempt) is safe.
        else:
            reply_url = reconciled_url
            _record_side_effect_attempt(
                ledger,
                session=session,
                item_id=item_id,
                lease_id=lease_id,
                agent_id=agent_id,
                side_effect_type="github_reply",
                idempotency_key=reply_key,
                status="succeeded",
                timestamp=timestamp,
                external_url=reply_url,
            )
            ledger.append_event(
                session_id=str(session["session_id"]),
                item_id=item_id,
                lease_id=lease_id,
                agent_id=agent_id,
                role="publisher",
                event_type="reply_reconciled",
                payload={"thread_id": thread_id, "reply_url": reply_url, "idempotency_key": reply_key},
                timestamp=timestamp,
            )
    if not reply_url:
        reply_url = _execute_github_side_effect(
            ledger,
            session=session,
            repo=repo,
            pr_number=pr_number,
            item_id=item_id,
            lease_id=lease_id,
            agent_id=agent_id,
            side_effect_type="github_reply",
            idempotency_key=reply_key,
            timestamp=timestamp,
            client=client,
            thread_id=thread_id,
            reply_body=plan["render_reply"](),
        )
        ledger.append_event(
            session_id=str(session["session_id"]),
            item_id=item_id,
            lease_id=lease_id,
            agent_id=agent_id,
            role="publisher",
            event_type="reply_posted",
            payload={"thread_id": thread_id, "reply_url": reply_url, "idempotency_key": reply_key},
            timestamp=timestamp,
        )
    item["reply_posted"] = True
    item["reply_url"] = reply_url
    item["reply_evidence"] = {"reply_url": reply_url, "author_login": publisher_login or agent_id}

    resolve_state = side_effect_outbox.side_effect_state(
        session, effect_type="github_resolve", idempotency_key=resolve_key
    )
    resolved = resolve_state is not None and resolve_state["status"] == "succeeded"
    if not resolved and not item.get("thread_resolved"):
        if resolve_state is not None and resolve_state["owner_alive"]:
            raise side_effect_outbox.side_effect_in_progress(session, effect_type="github_resolve")
        _execute_github_side_effect(
            ledger,
            session=session,
            repo=repo,
            pr_number=pr_number,
            item_id=item_id,
            lease_id=lease_id,
            agent_id=agent_id,
            side_effect_type="github_resolve",
            idempotency_key=resolve_key,
            timestamp=timestamp,
            client=client,
            thread_id=thread_id,
        )
        ledger.append_event(
            session_id=str(session["session_id"]),
            item_id=item_id,
            lease_id=lease_id,
            agent_id=agent_id,
            role="publisher",
            event_type="thread_resolved",
            payload={"thread_id": thread_id, "idempotency_key": resolve_key},
            timestamp=timestamp,
        )
        _wait_for_remote_thread_resolution(client, thread_id)

    item["state"] = "closed"
    item["status"] = "CLOSED"
    item["blocking"] = False
    item["handled"] = True
    item["thread_resolved"] = True
    item["handled_at"] = timestamp
    item["claimed_by"] = None
    item["claimed_at"] = None
    item["lease_expires_at"] = None
    item.pop("active_lease_id", None)
    ledger.append_event(
        session_id=str(session["session_id"]),
        item_id=item_id,
        lease_id=lease_id,
        agent_id=agent_id,
        role="publisher",
        event_type="response_published",
        payload={"thread_id": thread_id, "reply_url": reply_url},
        timestamp=timestamp,
    )
    return item_id


def _manual_reply_after_attempt(ledger: EvidenceLedger, item_id: str, key: str, login: str) -> str | None:
    if not login:
        return None
    for event in reversed(ledger.load()):
        if event.item_id != item_id:
            continue
        payload = event.payload
        if event.event_type == "side_effect_attempt" and payload.get("idempotency_key") == key:
            break
        if event.event_type == "reply_posted" and payload.get("source") == "manual_reconcile":
            url = payload.get("reply_url")
            if payload.get("author_login") == login and isinstance(url, str) and url.strip():
                return url
    return None


def _sent_reply_digest(ledger: EvidenceLedger, item_id: str, key: str) -> str | None:
    for event in reversed(ledger.load(event_type="side_effect_attempt")):
        payload = event.payload
        if event.item_id == item_id and payload.get("idempotency_key") == key and payload.get("status") == "in_flight":
            digest = payload.get("reply_body_sha256")
            return digest if isinstance(digest, str) else None
    return None


def _reply_body_sha256(body: str) -> str:
    return hashlib.sha256(body.rstrip("\r\n").encode()).hexdigest()


def _marked_reply(key: str, nonce: str, body: str) -> str:
    digest = hashlib.sha256(f"{key}:{nonce}".encode()).hexdigest()
    marker = f"<!-- gh-address-cr:reply-v1:{digest} -->"
    footer = f"{REPLY_ATTRIBUTION}\n"
    if body.endswith(footer):
        return f"{body.removesuffix(footer)}{marker}\n\n{footer}"
    return f"{body}\n\n{marker}"


def _read_thread_for_reconciliation(client: Any, repo: str, pr_number: str, thread_id: str) -> dict[str, Any]:
    try:
        threads = client.list_threads(repo, pr_number)
        return next((row for row in threads if isinstance(row, dict) and row.get("id") == thread_id), {})
    except Exception:
        return {}


def _matching_reply_url(thread: dict[str, Any], login: str, expected_digest: str | None) -> str | None:
    url = thread.get("latest_url")
    body = thread.get("latest_body")
    if (
        login
        and expected_digest
        and isinstance(body, str)
        and _reply_body_sha256(body) == expected_digest
        and thread.get("latest_author_login") == login
        and thread.get("viewer_reply_checked") is True
        and thread.get("viewer_replied") is True
        and isinstance(url, str)
        and url.strip()
        and url == thread.get("viewer_reply_url")
    ):
        return url
    return None


def _publisher_never_replied(thread: dict[str, Any]) -> bool:
    return thread.get("viewer_reply_checked") is True and thread.get("viewer_replied") is False


def _wait_for_remote_thread_resolution(
    client: Any,
    thread_id: str,
    *,
    max_attempts: int = 2,
    sleep_seconds: float = 1.0,
) -> None:
    # One node lookup per check, not a full PR thread listing: the wait only needs this thread's state.
    is_thread_resolved = getattr(client, "is_thread_resolved", None)
    if not callable(is_thread_resolved):
        return
    for attempt in range(max_attempts):
        try:
            if is_thread_resolved(thread_id):
                return
        except Exception:
            return
        if attempt < max_attempts - 1:
            time.sleep(sleep_seconds)


def publish_github_thread_responses(
    repo: str,
    pr_number: str,
    *,
    github_client: Any | None = None,
    agent_id: str = "gh-address-cr-publisher",
    now: datetime | None = None,
) -> dict[str, Any]:
    """Publish accepted responses, replaying from fresh state when another writer committed first.

    Every GitHub mutation runs through the canonical outbox, so a replay reuses
    each recorded result and performs no new mutation for work already done.
    """
    return session_store.retry_on_stale_revision(
        lambda: _publish_once(repo, pr_number, github_client=github_client, agent_id=agent_id, now=now)
    )


def _publish_once(
    repo: str,
    pr_number: str,
    *,
    github_client: Any | None,
    agent_id: str,
    now: datetime | None,
) -> dict[str, Any]:
    _configure_publish_telemetry(repo, pr_number)
    session = session_store.load_session(repo, pr_number)
    ledger = _ledger(session)
    client = github_client or GitHubClient()
    publish_items = _publish_ready_items(session)
    if not publish_items:
        return {
            "status": "NO_PUBLISH_READY_ITEMS",
            "repo": repo,
            "pr_number": str(pr_number),
            "published_count": 0,
        }
    # The login lookup is a read independent of the stack refresh; run it alongside so the
    # blocking stack check still raises first and no GitHub write has happened either way.
    stack_outcome, login_outcome = gather_reads(
        lambda: _verify_publish_revision_bindings(repo, str(pr_number), session, publish_items, client),
        lambda: _publisher_login(client),
    )
    stack_outcome.unwrap()
    publisher_login = login_outcome.unwrap()

    plans = _build_publish_plans(session, ledger, publish_items, repo, pr_number, agent_id, client)

    published: list[str] = []
    for plan in plans:
        # Stamp at execution time, after the session was loaded: a timestamp taken before the
        # GitHub reads can predate an acceptance that landed meanwhile, which would project as
        # verified-before-addressed (docs/rfcs/042-telemetry-overhead-signal). An injected `now`
        # still pins the stamp for deterministic callers.
        item_id = _execute_single_publish_plan(
            plan,
            repo,
            pr_number,
            session,
            ledger,
            client,
            publisher_login,
            agent_id,
            _format_timestamp(_coerce_now(now)),
        )
        published.append(item_id)

    session_store.save_session(repo, pr_number, session)
    return {
        "status": "PUBLISH_COMPLETE",
        "repo": repo,
        "pr_number": str(pr_number),
        "published_count": len(published),
        "published_items": published,
    }


def _verify_publish_revision_bindings(
    repo: str,
    pr_number: str,
    session: dict[str, Any],
    publish_items: list[tuple[str, dict[str, Any]]],
    client: Any,
) -> None:
    was_known_stacked = session_store.has_observed_stack_membership(session)
    item_bindings = [
        (item_id, response.get("revision_binding"))
        for item_id, item in publish_items
        if isinstance((response := item.get("accepted_response")), dict)
    ]
    try:
        current = client.get_stack_context(repo, pr_number)
    except Exception as exc:
        raise WorkflowError(
            status=protocol_codes.PUBLISH_BLOCKED,
            reason_code=protocol_codes.STACK_CONTEXT_UNAVAILABLE,
            waiting_on="stack_refresh",
            exit_code=5,
            message="Publish blocked because stacked-PR context could not be refreshed.",
        ) from exc
    reason: str | None
    if not isinstance(current, StackContext):
        reason = protocol_codes.STACK_CONTEXT_UNAVAILABLE
    else:
        session_store.cache_pull_request_context(session, current.to_dict())
        if current.availability == "invalid":
            reason = protocol_codes.STACK_CONTEXT_INVALID
        elif current.availability == "unavailable" and was_known_stacked:
            reason = protocol_codes.STACK_CONTEXT_UNAVAILABLE
        else:
            bound_items = [(item_id, binding) for item_id, binding in item_bindings if isinstance(binding, dict)]
            compared_items = item_bindings if current.availability == "present" else bound_items
            reason = next(
                (
                    mismatch
                    for _item_id, binding in compared_items
                    if (mismatch := compare_revision_binding(binding, current)) is not None
                ),
                None,
            )
    if reason is not None:
        waiting_on = (
            "validation_evidence"
            if reason == protocol_codes.FINAL_GATE_UNBOUND_REVISION_EVIDENCE
            else "stack_refresh"
        )
        raise WorkflowError(
            status=protocol_codes.PUBLISH_BLOCKED,
            reason_code=reason,
            waiting_on=waiting_on,
            exit_code=5,
            message=f"Publish blocked before GitHub side effects: {reason}",
            payload=(
                stack_diagnostic_payload(current)
                if isinstance(current, StackContext)
                and reason in {protocol_codes.STACK_CONTEXT_INVALID, protocol_codes.STACK_CONTEXT_UNAVAILABLE}
                else {}
            ),
        )


def _configure_publish_telemetry(repo: str, pr_number: str) -> None:
    from gh_address_cr.core.telemetry import configure_context_safely

    configure_context_safely(repo, pr_number)


def _publish_ready_items(session: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    ready: list[tuple[str, dict[str, Any]]] = []
    for item_id, item in _items(session).items():
        if item.get("item_kind") != "github_thread":
            continue
        if str(item.get("state") or "").lower() == "publish_ready":
            ready.append((item_id, item))
    return ready


def _publisher_login(client: Any) -> str:
    viewer_login = getattr(client, "viewer_login", None)
    if callable(viewer_login):
        try:
            return str(viewer_login() or "").strip()
        except GitHubError:
            return ""
    return ""


def _github_thread_id(item_id: str, item: dict[str, Any]) -> str:
    for key in ("thread_id", "origin_ref"):
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    if item_id.startswith("github-thread:"):
        return item_id.removeprefix("github-thread:").strip()
    return ""


def validate_fix_reply_for_submit(item: dict[str, Any], response: dict[str, Any]) -> str | None:
    fix_reply = response.get("fix_reply")
    if not isinstance(fix_reply, dict):
        return protocol_codes.MISSING_PUBLISH_REPLY
    files = _normalize_string_list(fix_reply.get("files") or response.get("files"))
    if not files:
        return "MISSING_FIX_REPLY_FILES"
    validation_commands = _normalize_validation_commands(response.get("validation_commands"))
    test_command = str(fix_reply.get("test_command") or " && ".join(validation_commands)).strip()
    test_result = str(fix_reply.get("test_result") or ("passed" if validation_commands else "")).strip()
    if not test_command:
        return "MISSING_FIX_REPLY_TEST_COMMAND"
    if not test_result:
        return "MISSING_FIX_REPLY_TEST_RESULT"
    _, severity_error = _fix_reply_severity_for_publish(fix_reply, item)
    if severity_error:
        return severity_error
    return None


def _hydrate_publish_response(
    session: dict[str, Any],
    item: dict[str, Any],
    response: dict[str, Any],
    *,
    default_commit_hash: str,
) -> dict[str, Any]:
    hydrated = dict(response)
    fix_reply = hydrated.get("fix_reply")
    if not isinstance(fix_reply, dict):
        return hydrated
    hydrated_fix_reply = dict(fix_reply)
    if not str(hydrated_fix_reply.get("commit_hash") or "").strip():
        commit_hash = _item_commit_hash(item) or default_commit_hash
        if commit_hash:
            hydrated_fix_reply["commit_hash"] = commit_hash
    hydrated["fix_reply"] = hydrated_fix_reply
    return hydrated


def _require_fallback_commit_in_pr(
    session: dict[str, Any],
    ledger: Any,
    item_id: str,
    agent_id: str,
    repo: str,
    pr_number: str,
    client: Any,
    commit: str,
) -> None:
    """Block before posting when the local-HEAD fallback is not a commit of this PR.

    The fallback reads the checkout's HEAD, so a checkout on another branch, or an
    unpushed fix, would cite a commit reviewers cannot find in the PR (Spec 039 R3).
    It is recomputed on every publish, so checking out the pushed PR branch recovers.
    """
    if not commit or commit_in_pr(commit, client.list_pr_commit_shas(repo, str(pr_number))):
        return
    head_ref = project_context_summary(session, selected_item_id=None)["pull_request"]["head_ref"]
    branch = f"`{head_ref}`" if head_ref else "the pull request's head branch"
    recovery = f"Push the fix, check out {branch} at the pushed commit, then rerun publish."
    _record_publish_blocked(session, ledger, item_id, agent_id, protocol_codes.COMMIT_NOT_IN_PR)
    session_store.save_session(repo, pr_number, session)
    raise WorkflowError(
        status=protocol_codes.PUBLISH_BLOCKED,
        reason_code=protocol_codes.COMMIT_NOT_IN_PR,
        waiting_on="commit_evidence",
        exit_code=5,
        message=(
            f"The fix reply would cite the local HEAD {commit[:7]}, which is not a commit of this pull request. "
            f"Push the fix, check out {branch} at the pushed commit, then rerun "
            f"`gh-address-cr agent publish {repo} {pr_number}`."
        ),
        # The accepted fix cited no commit, so the generic "resubmit with the pushed commit"
        # remediation would send the agent to the wrong command.
        payload={
            "item_id": item_id,
            "remediation": {
                "summary": f"The local HEAD fallback is not a commit of this pull request. {recovery}",
                "command": command_templates.publish(repo, pr_number),
            },
        },
    )


def _default_commit_hash_for_publish(session: dict[str, Any]) -> str:
    return _commit_hash_from_evidence(session.get("commit_evidence")) or _git_head_commit()


def _item_commit_hash(item: dict[str, Any]) -> str:
    return _commit_hash_from_evidence(item.get("commit_evidence"))


def _commit_hash_from_evidence(source: Any) -> str:
    if not isinstance(source, dict):
        return ""
    for key in ("commit_hash", "head_sha", "sha"):
        value = source.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _git_head_commit() -> str:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except Exception:
        return ""
    if result.returncode != 0:
        return ""
    return result.stdout.strip()


def publish_reply_body(item: dict[str, Any], response: dict[str, Any]) -> tuple[str | None, str | None]:
    resolution = str(response.get("resolution") or item.get("publish_resolution") or "")
    reply_markdown = response.get("reply_markdown")

    if resolution != "fix":
        if resolution == "reject":
            payload = [reply_markdown.strip()] if isinstance(reply_markdown, str) and reply_markdown.strip() else []
            return render_reject_reply(payload), None
        if not isinstance(reply_markdown, str) or not reply_markdown.strip():
            return None, protocol_codes.MISSING_PUBLISH_REPLY
        if resolution == "clarify":
            return render_clarify_reply([reply_markdown.strip()]), None
        if resolution == "defer":
            return render_defer_reply([reply_markdown.strip()]), None
        return reply_markdown, None
    fix_reply = response.get("fix_reply")
    if not isinstance(fix_reply, dict):
        return None, protocol_codes.MISSING_PUBLISH_REPLY
    submit_error = validate_fix_reply_for_submit(item, response)
    if submit_error:
        return None, submit_error
    commit_hash = str(fix_reply.get("commit_hash") or "").strip()
    if not commit_hash:
        return None, protocol_codes.MISSING_FIX_REPLY_COMMIT_HASH
    files = _normalize_string_list(fix_reply.get("files") or response.get("files"))
    if not files:
        return None, "MISSING_FIX_REPLY_FILES"
    validation_commands = _normalize_validation_commands(response.get("validation_commands"))
    test_command = str(fix_reply.get("test_command") or " && ".join(validation_commands)).strip()
    test_result = str(fix_reply.get("test_result") or ("passed" if validation_commands else "")).strip()
    if not test_command:
        return None, "MISSING_FIX_REPLY_TEST_COMMAND"
    if not test_result:
        return None, "MISSING_FIX_REPLY_TEST_RESULT"
    severity, severity_error = _fix_reply_severity_for_publish(fix_reply, item)
    if severity_error:
        return None, severity_error
    why = str(fix_reply.get("why") or "Addressed the CR with targeted changes and validation evidence.").strip()
    summary = str(fix_reply.get("summary") or "").strip() or None
    review_priority, review_priority_note = review_priority_for_publish(item)
    try:
        return render_fix_reply(
            severity,
            [commit_hash, ",".join(files), test_command, test_result, why],
            summary=summary,
            review_priority=review_priority,
            review_priority_note=review_priority_note,
        ), None
    except SystemExit as exc:
        return None, str(exc) or protocol_codes.MISSING_PUBLISH_REPLY


def _side_effect_key(session: dict[str, Any], item_id: str, side_effect_type: str) -> str:
    return f"{session['session_id']}:{item_id}:{side_effect_type}"


def _execute_github_side_effect(
    ledger: EvidenceLedger,
    *,
    session: dict[str, Any],
    repo: str,
    pr_number: str,
    item_id: str,
    lease_id: str | None,
    agent_id: str,
    side_effect_type: str,
    idempotency_key: str,
    timestamp: str,
    client: Any,
    thread_id: str,
    reply_body: str | None = None,
) -> Any:
    """Run one GitHub mutation under its outbox execution guard.

    The guard is held from the committed ``in_flight`` attempt until the result
    commits, so a concurrent publisher sees the command as running instead of
    reconciling or repeating it. If the process dies mid-call, the lock is
    released by the OS and the next load demotes the attempt to ``unknown``.
    """

    def record(
        status: str, *, external_url: str | None = None, last_error: str | None = None,
        reply_body_sha256: str | None = None, request_not_sent: bool = False,
    ) -> None:
        _record_side_effect_attempt(
            ledger,
            session=session,
            item_id=item_id,
            lease_id=lease_id,
            agent_id=agent_id,
            side_effect_type=side_effect_type,
            idempotency_key=idempotency_key,
            status=status,
            timestamp=timestamp,
            external_url=external_url,
            last_error=last_error,
            reply_body_sha256=reply_body_sha256,
            request_not_sent=request_not_sent,
        )

    with side_effect_outbox.execution_guard(
        session, effect_type=side_effect_type, idempotency_key=idempotency_key
    ) as nonce:
        marked = _marked_reply(idempotency_key, nonce, reply_body) if reply_body is not None else None
        record("in_flight", reply_body_sha256=_reply_body_sha256(marked) if marked is not None else None)
        try:
            if marked is not None:
                result = client.post_reply(repo, str(pr_number), thread_id, marked)
            else:
                client.resolve_thread(repo, str(pr_number), thread_id)
                result = thread_id
        except GitHubError as exc:
            not_sent = isinstance(exc, GitHubRequestNotSent) or (
                isinstance(exc, GitHubAuthError) and exc.diagnostics.get("returncode") == 4
            )
            record("failed", last_error=str(exc), request_not_sent=not_sent)
            session_store.save_session(repo, pr_number, session)
            raise _publish_error(repo, pr_number, item_id, exc) from exc
        record("succeeded", external_url=result)
    return result


def _record_side_effect_attempt(
    ledger: EvidenceLedger,
    *,
    session: dict[str, Any],
    item_id: str,
    lease_id: str | None,
    agent_id: str,
    side_effect_type: str,
    idempotency_key: str,
    status: str,
    timestamp: str,
    external_url: str | None = None,
    last_error: str | None = None,
    reply_body_sha256: str | None = None,
    request_not_sent: bool = False,
) -> None:
    attempt = SideEffectAttempt.new(
        session_id=str(session["session_id"]),
        item_id=item_id,
        side_effect_type=side_effect_type,
        idempotency_key=idempotency_key,
        status=status,
        retry_count=0,
        last_error=last_error,
        reply_body_sha256=reply_body_sha256,
        request_not_sent=request_not_sent,
        external_url=external_url,
        timestamp=timestamp,
    )
    ledger.record_side_effect_attempt(
        attempt=attempt,
        lease_id=lease_id,
        agent_id=agent_id,
        timestamp=timestamp,
    )


def _record_publish_blocked(
    session: dict[str, Any],
    ledger: EvidenceLedger,
    item_id: str,
    agent_id: str,
    reason_code: str,
) -> None:
    ledger.append_event(
        session_id=str(session["session_id"]),
        item_id=item_id,
        lease_id=None,
        agent_id=agent_id,
        role="publisher",
        event_type="publish_blocked",
        payload={"reason_code": reason_code},
    )


def _publish_error(repo: str, pr_number: str, item_id: str, exc: GitHubError) -> WorkflowError:
    payload = {"item_id": item_id, "retryable": exc.retryable, "repo": repo, "pr_number": str(pr_number)}
    if exc.diagnostics:
        payload["diagnostics"] = exc.diagnostics
    return WorkflowError(
        status=protocol_codes.PUBLISH_BLOCKED,
        reason_code=exc.reason_code,
        waiting_on=github_waiting_on(exc.diagnostics),
        exit_code=5,
        message=f"GitHub publish failed for {item_id}: {exc}",
        payload=payload,
    )

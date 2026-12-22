"""Reason-code remediation carried inline on error summaries.

`status-action-map.md` documents ~45 of the codes the runtime can emit, so an
agent that hits an undocumented one pays a reference-doc read and still finds
nothing. This module answers the same question in the payload the agent already
parsed, for the families that actually recur in the fix loop.

Coverage is deliberately partial and cannot be otherwise:
`agent_protocol_submission.required_response_field` mints codes from
`f"MISSING_{field.upper()}"`, so the emitted set is open by construction. Every
unmatched code resolves through `_fallback`, never a KeyError.
"""

from __future__ import annotations

from gh_address_cr.core import command_templates, protocol_codes

_RESPONSE_SHAPE_CODES = frozenset(
    {
        "RESPONSE_FILE_NOT_FOUND",
        "INVALID_RESPONSE_JSON",
        "INVALID_RESPONSE_SHAPE",
        "BATCH_RESPONSE_FILE_NOT_FOUND",
        "INVALID_BATCH_RESPONSE_JSON",
        "INVALID_BATCH_RESPONSE_SHAPE",
    }
)

_PR_SCOPE_CODES = frozenset({"NO_ACTIVE_PR_SCOPE", "AMBIGUOUS_PR_SCOPE", "PARTIAL_PR_SCOPE"})


def _fallback(repo: str, pr_number: str) -> dict[str, str]:
    return {
        "summary": (
            "Read `reason_code` and `waiting_on`, then pick the matching template from `commands`. "
            "Consult `references/status-action-map.md` only if neither names the next step."
        ),
        "command": command_templates.address(repo, pr_number),
    }


def remediation_for(reason_code: str | None, *, repo: str, pr_number: str) -> dict[str, str]:
    """Map a reason_code to its next action, falling back for unregistered codes."""
    code = str(reason_code or "")

    if code in _RESPONSE_SHAPE_CODES:
        return {
            "summary": (
                "The response file is missing or is not the shape the runtime issued. "
                "Rewrite it from the `response_skeleton_path` in the ActionRequest, then resubmit."
            ),
            "command": command_templates.submit(repo, pr_number),
        }

    if code in _PR_SCOPE_CODES:
        return {
            "summary": (
                "The PR target could not be resolved from cached sessions. "
                "Pass `<owner/repo> <pr_number>` explicitly instead of relying on the implicit scope."
            ),
            "command": command_templates.address(repo, pr_number),
        }

    # MISSING_CLASSIFICATION_NOTE has no protocol_codes constant -- it's a raw literal
    # at its one call site (agent_protocol.py), not centralized there either.
    if code == protocol_codes.MISSING_CLASSIFICATION or code == "MISSING_CLASSIFICATION_NOTE":
        return {
            "summary": "Record triage classification evidence with a note before requesting a fixer lease.",
            "command": command_templates.classify(repo, pr_number),
        }

    if code == protocol_codes.COMMIT_NOT_IN_PR:
        return {
            "summary": (
                "The cited commit is not one of this pull request's commits. A hex SHA of four or more "
                "characters is enough; shorter prefixes and refs such as HEAD never match. Push the fix to the "
                "PR head branch, re-read its SHA after any rebase or amend, then rerun the rejected command "
                "citing it, keeping its other flags (such as `--closed`): `--commit` on `agent resolve`, or "
                "`fix_reply.commit_hash` in the file passed to `agent submit` / `agent resolve --input`."
            ),
            # Raised from item, submit, --closed, --input and --files routes: any single
            # route-specific template would send some of them down the wrong path.
            "command": command_templates.address(repo, pr_number),
        }

    if code == protocol_codes.STALE_THREADS_REQUIRE_RESOLVE_STALE:
        return {
            "summary": (
                "The `--input` batch includes STALE or outdated GitHub threads (`item_ids`); nothing was "
                "recorded, and `--input` does not accept `--stale`. Drop those ids from the batch file and "
                "resubmit the rest, then resolve them with a `--disposition fix --files ... --why <why> --stale` fix, "
                "or item by item (`agent resolve <item_id> --disposition fix ...`, or "
                "`--disposition clarify|reject|defer --why <text>` to decline)."
            ),
            "command": command_templates.resolve_stale(repo, pr_number),
        }

    if code == protocol_codes.MISSING_PUBLISH_REPLY or code == protocol_codes.MISSING_FIX_REPLY_COMMIT_HASH:
        return {
            "summary": (
                "Publish needs structured reply evidence: `fix_reply` must be a JSON object, "
                "and commit evidence must exist in the session or at Git HEAD."
            ),
            "command": command_templates.publish(repo, pr_number),
        }

    if code == protocol_codes.LEASE_LOCKED_ITEM:
        # Generated, not hand-written: a command spelled out in prose drifts from the real
        # one and loses its `gh-address-cr` prefix, which is not copy-pasteable.
        item_mode_next = command_templates.next_fixer_for_item(repo, pr_number, "<item_id>", agent_id="<agent_id>")
        return {
            "summary": (
                "An active lease holds this item. Read `lease_recovery` on this payload before "
                "retrying: `reason_code` `LEASE_RECOVERY_STOP` means another agent or role owns it. "
                "`LEASE_ACTIVE` means you own it but cannot be handed the request back, so this is a "
                "non-fixer role, a lease you already submitted against, or a lease with no request on "
                "record; submit against the ActionRequest you hold. A fixer re-enters its own active "
                f"lease with the item-mode form `{item_mode_next}`; without `--item-id` that item is "
                "skipped as already leased and the command answers `NO_ELIGIBLE_ITEM` instead. "
                f"`{command_templates.reclaim(repo, pr_number)}` only expires leases past their TTL, "
                "so it will not free a still-valid one."
            ),
            "command": command_templates.leases(repo, pr_number),
        }

    if code in {protocol_codes.STALE_REVISION, protocol_codes.PERSISTENCE_BUSY}:
        return {
            "summary": (
                "A concurrent gh-address-cr command held or changed the runtime store. The failed command made "
                "no change; rerun the same command, which reloads the current state."
            ),
            "command": command_templates.address(repo, pr_number),
        }

    if code == protocol_codes.PERSISTENCE_INVALID:
        return {
            "summary": (
                "The runtime store failed an integrity check. Stop and do not edit session.json, evidence.jsonl, "
                "or runtime.sqlite3, or delete legacy-v1-recovery. Report it with submit-feedback."
            ),
            "command": "gh-address-cr submit-feedback",
        }

    if code == protocol_codes.DISPATCH_PROJECTION_FAILED:
        return {
            "summary": (
                "The orchestrator could not build a worker dispatch after the runtime claimed the item, and "
                "released that claim. Rerun the step; inspect leases first if the release also failed."
            ),
            "command": command_templates.leases(repo, pr_number),
        }

    if code == protocol_codes.SIDE_EFFECT_IN_PROGRESS:
        return {
            "summary": (
                "Another live process is executing this GitHub side effect. Wait for it to finish, then rerun "
                "publish; the canonical outbox reuses its recorded result instead of repeating the effect."
            ),
            "command": command_templates.publish(repo, pr_number),
        }

    if code == protocol_codes.MISSING_DISPOSITION:
        return {
            "summary": (
                "Evaluate the thread against the codebase and contract scope first, then rerun `agent resolve` "
                "with an explicit `--disposition <fix|trivial|reject|clarify|defer>` and non-empty `--why <text>` "
                "(or use `--input <batch-response.json>` for per-thread batch evidence)."
            ),
            "command": command_templates.address(repo, pr_number),
        }

    if code == "MISSING_RESOLVE_ARGS":
        return {
            "summary": (
                "Rerun `agent resolve` with every required evidence flag for your chosen `--disposition`, "
                "including a non-empty `--why <text>` triage rationale."
            ),
            "command": command_templates.address(repo, pr_number),
        }

    if code.startswith("MISSING_"):
        return {
            "summary": (
                f"The runtime rejected the submission for `{code}`. Add the named evidence field to the "
                "response file issued at `response_skeleton_path`, then resubmit — do not substitute a different field."
            ),
            "command": command_templates.submit(repo, pr_number),
        }

    return _fallback(repo, pr_number)

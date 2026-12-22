from __future__ import annotations

import shlex

# This module builds human-readable command strings shown to the user/agent as
# copy-paste suggestions. They are NOT executed here, so the goal is legibility,
# not shell-safe construction. Never feed the output of these helpers to a shell;
# build an argv list and run it without `shell=True` instead.


def quote_arg(value: str) -> str:
    text = str(value)
    # Keep angle-bracket placeholders (e.g. "<item_id>") literal so suggestions read
    # naturally. Real argument values are never of this shape.
    if text.startswith("<") and text.endswith(">"):
        return text
    return shlex.quote(text)


def shell_command(*parts: str) -> str:
    return " ".join(quote_arg(part) for part in parts)


def address(repo: str, pr_number: str) -> str:
    return shell_command("gh-address-cr", "address", repo, pr_number, "--lean")


def review(repo: str, pr_number: str) -> str:
    return shell_command("gh-address-cr", "review", repo, pr_number)


def review_auto_simple(repo: str, pr_number: str) -> str:
    return shell_command("gh-address-cr", "review", "--auto-simple", repo, pr_number, "--lean")


def findings_refresh(repo: str, pr_number: str) -> str:
    return shell_command(
        "gh-address-cr",
        "findings",
        repo,
        pr_number,
        "--input",
        "<findings.json>",
        "--source",
        "<source>",
    )


def threads(repo: str, pr_number: str) -> str:
    return shell_command("gh-address-cr", "threads", repo, pr_number, "--lean")


def threads_full(repo: str, pr_number: str) -> str:
    """Thread rows with full review bodies (the lean form omits them)."""
    return shell_command("gh-address-cr", "threads", repo, pr_number)


def classify(repo: str, pr_number: str) -> str:
    return shell_command(
        "gh-address-cr",
        "agent",
        "classify",
        repo,
        pr_number,
        "<item_id>",
        "--classification",
        "<fix|clarify|defer|reject>",
        "--note",
        "<note>",
    )


def next_fixer(repo: str, pr_number: str) -> str:
    return shell_command(
        "gh-address-cr",
        "agent",
        "next",
        repo,
        pr_number,
        "--role",
        "fixer",
        "--agent-id",
        "<agent_id>",
    )


def next_fixer_for_item(
    repo: str,
    pr_number: str,
    item_id: str,
    *,
    agent_id: str = "gh-address-cr-agent",
) -> str:
    return shell_command(
        "gh-address-cr",
        "agent",
        "next",
        repo,
        pr_number,
        "--role",
        "fixer",
        "--agent-id",
        agent_id,
        "--item-id",
        item_id,
    )


def batch_next(repo: str, pr_number: str, *, files: list[str] | None = None) -> str:
    parts = [
        "gh-address-cr",
        "agent",
        "next",
        repo,
        pr_number,
        "--batch",
        "--agent-id",
        "<agent_id>",
    ]
    if files:
        # `--files` is parsed as a comma-separated list downstream, so a path
        # containing a comma cannot round-trip. Drop such paths; if none survive,
        # emit a literal placeholder so the suggestion still includes --files.
        usable = sorted(path for path in files if path and "," not in path)
        if usable:
            parts.extend(["--files", ",".join(usable)])
        else:
            parts.extend(["--files", "<paths>"])
    return shell_command(*parts)


def submit(repo: str, pr_number: str, *, input_path: str = "response.json") -> str:
    return shell_command("gh-address-cr", "agent", "submit", repo, pr_number, "--input", input_path)


def resolve_single(repo: str, pr_number: str) -> str:
    return resolve_item(repo, pr_number, "<item_id>")


def resolve_item(repo: str, pr_number: str, item_id: str) -> str:
    return shell_command(
        "gh-address-cr",
        "agent",
        "resolve",
        repo,
        pr_number,
        item_id,
        "--disposition",
        "fix",
        "--commit",
        "<sha>",
        "--files",
        "<paths>",
        "--summary",
        "<text>",
        "--why",
        "<text>",
        "--validation",
        "<cmd=passed>",
    )


def resolve_item_decline(
    repo: str,
    pr_number: str,
    item_id: str = "<item_id>",
    *,
    resolution: str = "<clarify|defer|reject>",
) -> str:
    return shell_command(
        "gh-address-cr",
        "agent",
        "resolve",
        repo,
        pr_number,
        item_id,
        "--disposition",
        resolution,
        "--why",
        "<text>",
    )


def resolve_batch(repo: str, pr_number: str, *, input_path: str = "batch-response.json") -> str:
    return shell_command("gh-address-cr", "agent", "resolve", repo, pr_number, "--input", input_path)


def resolve_homogeneous(repo: str, pr_number: str) -> str:
    return shell_command(
        "gh-address-cr",
        "agent",
        "resolve",
        repo,
        pr_number,
        "--disposition",
        "fix",
        "--commit",
        "<sha>",
        "--files",
        "<paths>",
        "--validation",
        "<cmd=passed>",
        "--why",
        "<why>",
    )


def resolve_decline(repo: str, pr_number: str, *, resolution: str = "<clarify|defer|reject>") -> str:
    return shell_command(
        "gh-address-cr",
        "agent",
        "resolve",
        repo,
        pr_number,
        "--disposition",
        resolution,
        "--files",
        "<paths>",
        "--why",
        "<why>",
    )


def resolve_stale(repo: str, pr_number: str) -> str:
    return shell_command(
        "gh-address-cr",
        "agent",
        "resolve",
        repo,
        pr_number,
        "--disposition",
        "fix",
        "--commit",
        "<sha>",
        "--files",
        "<paths>",
        "--validation",
        "<cmd=passed>",
        "--why",
        "<why>",
        "--stale",
    )


def evidence_add_validation(repo: str, pr_number: str, *, item_id: str = "<item_id>") -> str:
    return shell_command(
        "gh-address-cr",
        "agent",
        "evidence",
        "add",
        repo,
        pr_number,
        "--item-id",
        item_id,
        "--commit",
        "<sha>",
        "--files",
        "<paths>",
        "--validation",
        "<cmd=passed>",
    )


def evidence_add_reply(repo: str, pr_number: str, *, item_id: str = "<item_id>") -> str:
    return shell_command(
        "gh-address-cr",
        "agent",
        "evidence",
        "add",
        repo,
        pr_number,
        "--item-id",
        item_id,
        "--reply-url",
        "<reply_url>",
        "--author-login",
        "<login>",
    )


def resolve_closed_fix(repo: str, pr_number: str, item_id: str) -> str:
    return shell_command(
        "gh-address-cr", "agent", "resolve", repo, pr_number, item_id, "--closed",
        "--disposition", "fix", "--commit", "<sha>", "--files", "<paths>", "--summary", "<text>", "--why", "<text>",
        "--validation", "<cmd=passed>",
    )


def resolve_closed_clarify(repo: str, pr_number: str, item_id: str) -> str:
    return shell_command(
        "gh-address-cr", "agent", "resolve", repo, pr_number, item_id, "--closed",
        "--disposition", "clarify", "--why", "<text>",
    )


def evidence_add_reply_with_validation(repo: str, pr_number: str, *, item_id: str) -> str:
    return shell_command(
        "gh-address-cr",
        "agent",
        "evidence",
        "add",
        repo,
        pr_number,
        "--item-id",
        item_id,
        "--reply-url",
        "<reply_url>",
        "--author-login",
        "<login>",
        "--commit",
        "<sha>",
        "--files",
        "<paths>",
        "--validation",
        "<cmd=passed>",
    )


def publish(repo: str, pr_number: str) -> str:
    return shell_command("gh-address-cr", "agent", "publish", repo, pr_number)


def reclaim(repo: str, pr_number: str) -> str:
    return shell_command("gh-address-cr", "agent", "reclaim", repo, pr_number)


def leases(repo: str, pr_number: str) -> str:
    return shell_command("gh-address-cr", "agent", "leases", repo, pr_number)


def final_gate(repo: str, pr_number: str) -> str:
    return shell_command("gh-address-cr", "final-gate", repo, pr_number)


def final_gate_stack(repo: str, pr_number: str) -> str:
    return shell_command("gh-address-cr", "final-gate", repo, pr_number, "--stack")


def stack_member_recovery(
    repo: str,
    pr_number: str,
    reason_code: str | None,
    *,
    layer_reason_code: str | None = None,
) -> str:
    if reason_code in {"STACK_MEMBER_SESSION_MISSING", "STACK_MEMBER_SESSION_INVALID"}:
        return review_auto_simple(repo, pr_number)
    if reason_code == "STACK_MEMBER_BLOCKED":
        if layer_reason_code in {
            "FINAL_GATE_UNRESOLVED_REMOTE_THREADS",
            "FINAL_GATE_BLOCKING_GITHUB_ITEMS",
        }:
            return address(repo, pr_number)
        if layer_reason_code == "FINAL_GATE_MISSING_REPLY_EVIDENCE":
            return evidence_add_reply(repo, pr_number)
        if layer_reason_code in {
            "FINAL_GATE_MISSING_VALIDATION_EVIDENCE",
            "FINAL_GATE_STALE_REVISION_EVIDENCE",
            "FINAL_GATE_UNBOUND_REVISION_EVIDENCE",
        }:
            return evidence_add_validation(repo, pr_number)
        if layer_reason_code == "FINAL_GATE_BLOCKING_LOCAL_ITEMS":
            return review(repo, pr_number)
        return final_gate(repo, pr_number)
    if reason_code in {"STACK_CONTEXT_STALE", "STACK_CONTEXT_INVALID", "STACK_CONTEXT_UNAVAILABLE"}:
        return address(repo, pr_number)
    return "Inspect the named member state in GitHub, then rerun " + final_gate_stack(repo, pr_number)


def common_summary_commands(repo: str, pr_number: str) -> dict[str, str]:
    return {
        "address": address(repo, pr_number),
        "review_auto_simple": review_auto_simple(repo, pr_number),
        "threads": threads(repo, pr_number),
        "classify": classify(repo, pr_number),
        "next": next_fixer(repo, pr_number),
        "batch_next": batch_next(repo, pr_number),
        "submit": submit(repo, pr_number),
        "resolve_fix": resolve_single(repo, pr_number),
        "resolve_decline_item": resolve_item_decline(repo, pr_number),
        "resolve_batch": resolve_batch(repo, pr_number),
        "resolve_homogeneous": resolve_homogeneous(repo, pr_number),
        "resolve_decline": resolve_decline(repo, pr_number),
        "resolve_stale": resolve_stale(repo, pr_number),
        "publish": publish(repo, pr_number),
        "final_gate": final_gate(repo, pr_number),
    }

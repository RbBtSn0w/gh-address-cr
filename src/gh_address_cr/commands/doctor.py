from __future__ import annotations

import argparse
import shutil
from pathlib import Path
from typing import Any

from gh_address_cr.commands.common import write_json_summary
from gh_address_cr.core import session as session_store
from gh_address_cr.core.command_runner import run_cmd
from gh_address_cr.core.workflow import runtime_compatibility
from gh_address_cr.github.diagnostics import classify_github_failure

# Bound the `gh` network probes the doctor runs; a wedged CLI should not hang the check.
GH_DOCTOR_TIMEOUT_SECONDS = 30.0


def _doctor_check(name: str, passed: bool, *, detail: str | None = None, diagnostics: dict | None = None) -> dict:
    row: dict[str, Any] = {
        "name": name,
        "status": "passed" if passed else "failed",
    }
    if detail:
        row["detail"] = detail
    if diagnostics:
        row["diagnostics"] = diagnostics
    return row


def _run_doctor_gh_check(name: str, command: list[str]) -> dict:
    result = run_cmd(command, timeout=GH_DOCTOR_TIMEOUT_SECONDS)
    if result.returncode == 0:
        detail = result.stdout.strip()
        return _doctor_check(name, True, detail=detail or None)
    diagnostics = classify_github_failure(result.stderr, result.stdout, result.returncode, command)
    return _doctor_check(
        name,
        False,
        detail=result.stderr.strip() or result.stdout.strip() or None,
        diagnostics=diagnostics,
    )


def _doctor_writable_dir_check(name: str, path: Path) -> dict:
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / ".gh-address-cr-doctor-write-test"
        probe.write_text("ok\n", encoding="utf-8")
        probe.unlink()
    except OSError as exc:
        diagnostics = classify_github_failure(str(exc), "", None, [name, str(path)])
        return _doctor_check(name, False, detail=str(path), diagnostics=diagnostics)
    return _doctor_check(name, True, detail=str(path))


def handle_doctor_command(args: argparse.Namespace) -> int:
    repo = args.repo
    pr_number = args.pr_number
    checks: list[dict] = []

    gh_path = shutil.which("gh")
    checks.append(_doctor_check("gh_available", bool(gh_path), detail=gh_path or "GitHub CLI `gh` not found on PATH."))
    if gh_path:
        checks.append(_run_doctor_gh_check("gh_auth", ["gh", "auth", "status"]))
        checks.append(_run_doctor_gh_check("gh_viewer", ["gh", "api", "user"]))
        if repo:
            checks.append(_run_doctor_gh_check("repo_access", ["gh", "repo", "view", repo, "--json", "nameWithOwner"]))
    elif repo:
        checks.append(
            _doctor_check(
                "repo_access",
                False,
                detail="Repository access check requires GitHub CLI `gh`.",
            )
        )

    git_path = shutil.which("git")
    checks.append(_doctor_check("git_available", bool(git_path), detail=git_path or "Git CLI `git` not found on PATH."))

    compat = runtime_compatibility()
    compat_passed = compat.get("status") == "compatible"
    compat_detail = (
        f"runtime {compat.get('runtime_version')} >= {compat.get('minimum_runtime_version')} "
        f"(protocol {compat.get('required_protocol_version')}, skill {compat.get('required_skill_contract_version')})"
        if compat_passed
        else str(compat.get("message") or compat.get("reason_code") or "Runtime compatibility check failed.")
    )
    compat_diagnostics = (
        None
        if compat_passed
        else {
            "reason_code": compat.get("reason_code"),
            **({"remediation": compat["remediation"]} if compat.get("remediation") else {}),
            **({"details": compat["diagnostics"]} if compat.get("diagnostics") else {}),
        }
    )
    checks.append(
        _doctor_check(
            "runtime_compatibility",
            compat_passed,
            detail=compat_detail,
            diagnostics=compat_diagnostics,
        )
    )

    try:
        checks.append(_doctor_writable_dir_check("state_dir", session_store.state_dir()))
    except session_store.SessionError as exc:
        checks.append(_doctor_check("state_dir", False, detail=str(exc)))
    if repo and pr_number:
        try:
            checks.append(_doctor_writable_dir_check("workspace_dir", session_store.workspace_dir(repo, pr_number)))
        except session_store.SessionError as exc:
            checks.append(_doctor_check("workspace_dir", False, detail=str(exc)))

    failed = [check for check in checks if check["status"] != "passed"]
    summary = {
        "status": "FAILED" if failed else "PASSED",
        "reason_code": "DOCTOR_FAILED" if failed else "DOCTOR_PASSED",
        "repo": repo,
        "pr_number": str(pr_number) if pr_number else None,
        "checks": checks,
        "next_action": "Fix failed doctor checks, then rerun the original command."
        if failed
        else "Rerun the blocked gh-address-cr command.",
        "exit_code": 5 if failed else 0,
    }
    write_json_summary(summary)
    return int(summary["exit_code"])

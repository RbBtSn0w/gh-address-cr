#!/usr/bin/env python3
"""Classify changed repository paths into tiered CI lane outputs.

Pure Python 3.12+ stdlib only so the `changes` job in `.github/workflows/ci.yml`
can execute without installing third-party dependencies.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import subprocess
import sys
from pathlib import Path

PRIMARY_PYTHON_VERSION = "3.13"
FULL_PYTHON_VERSIONS = ["3.12", "3.13", "3.14"]

DOCS_CONTRACTS_ROOT_FILES = frozenset({
    "AGENTS.md",
    "README.md",
    "CONTRIBUTING.md",
    "CHANGELOG.md",
    "PRIVACY.md",
    "SECURITY.md",
    "TERMS.md",
})

DOCS_WEBSITE_EXACT_FILES = frozenset({"LICENSE"})
DOCS_WEBSITE_PREFIX_PATTERNS = (
    "docs/**",
    "website/**",
    ".vscode/**",
    ".github/ISSUE_TEMPLATE/**",
    ".github/PULL_REQUEST_TEMPLATE/**",
)
DOCS_CONTRACTS_PREFIX_PATTERNS = (
    "docs/**",
    ".github/ISSUE_TEMPLATE/**",
)

PYTHON_PATTERNS = (
    "src/**",
    "tests/**",
    "scripts/**",
    "pyproject.toml",
    ".github/workflows/ci.yml",
    ".github/workflows/pr-preview.yml",
)

OTEL_PATTERNS = (
    "pyproject.toml",
    "scripts/otel_min_constraints.py",
    "scripts/release/homebrew_support.py",
    "src/gh_address_cr/otel_tracing.py",
    "src/gh_address_cr/core/otel_*",
    "src/gh_address_cr/core/telemetry*",
    "src/gh_address_cr/core/host_telemetry/**",
    "tests/*otel*",
    "tests/*telemetry*",
    "tests/core/*otel*",
    "tests/core/*telemetry*",
    "tests/test_invocation_kind.py",
    "tests/test_compare_telemetry_by_runtime.py",
    "tests/test_command_runner_otel_span.py",
    "tests/test_command_reason_code_telemetry.py",
    "tests/test_runtime_packaging.py",
    ".github/workflows/ci.yml",
)

SKILL_PLUGIN_PATTERNS = (
    "skill/**",
    "assets/plugin/**",
    ".agents/**",
    "scripts/build_plugin_payload.py",
    "scripts/release/plugin_*.py",
    "tests/test_plugin_*.py",
    "tests/test_skill_docs.py",
    "pyproject.toml",
    ".github/workflows/ci.yml",
)

RELEASE_PATTERNS = (
    "package.json",
    "package-lock.json",
    "release.config.cjs",
    ".github/release-train/**",
    ".github/release-train.json",
    ".github/actions/**",
    ".github/workflows/release.yml",
    ".github/workflows/homebrew.yml",
    ".github/workflows/plugin-marketplace.yml",
    ".github/workflows/ci.yml",
    ".github/workflows/pr-preview.yml",
    ".github/workflows/pr-commit-semantics.yml",
    ".github/workflows/feedback-triage.yml",
    "scripts/release/**",
    "tests/release_*.test.mjs",
    "tests/branch_release_analysis.test.mjs",
    "tests/test_scheduled_release_contract.py",
    "tests/test_homebrew_release.py",
    "tests/test_actions_consolidation.py",
    "tests/test_pr_preview.py",
    "tests/test_plugin_marketplace_workflows.py",
)


def _normalize_path(raw_path: str) -> str:
    path = raw_path.strip()
    while path.startswith("./"):
        path = path[2:]
    return path


def _matches_any(path: str, patterns: tuple[str, ...]) -> bool:
    return any(fnmatch.fnmatch(path, pattern) for pattern in patterns)


def _is_docs_website(path: str) -> bool:
    if path in DOCS_WEBSITE_EXACT_FILES:
        return True
    if "/" not in path and fnmatch.fnmatch(path, "*.md"):
        return True
    return _matches_any(path, DOCS_WEBSITE_PREFIX_PATTERNS)


def _is_docs_contracts(path: str) -> bool:
    if path in DOCS_CONTRACTS_ROOT_FILES:
        return True
    return _matches_any(path, DOCS_CONTRACTS_PREFIX_PATTERNS)


def _is_recognized_non_python(path: str) -> bool:
    return (
        _is_docs_website(path)
        or _is_docs_contracts(path)
        or _matches_any(path, SKILL_PLUGIN_PATTERNS)
        or _matches_any(path, RELEASE_PATTERNS)
    )


def _is_python_trigger(path: str) -> bool:
    return _matches_any(path, PYTHON_PATTERNS) or not _is_recognized_non_python(path)


def _bool_str(value: bool) -> str:
    return "true" if value else "false"


def _parse_bool_flag(raw: str) -> bool:
    normalized = raw.strip().lower()
    if normalized == "true":
        return True
    if normalized == "false":
        return False
    raise argparse.ArgumentTypeError(f"expected 'true' or 'false', got {raw!r}")


def read_files_list(path: Path) -> list[str]:
    text = path.read_text(encoding="utf-8")
    return [normalized for line in text.splitlines() if (normalized := _normalize_path(line))]


def git_diff_files(base_rev: str) -> list[str]:
    cmd = [
        "git",
        "-c",
        "core.quotePath=false",
        "diff",
        "--name-only",
        "--no-renames",
        "-z",
        base_rev,
        "HEAD",
    ]
    result = subprocess.run(cmd, capture_output=True, check=False)
    if result.returncode != 0:
        stderr_text = result.stderr.decode("utf-8", errors="replace").strip()
        detail = f": {stderr_text}" if stderr_text else ""
        raise RuntimeError(f"git diff against {base_rev} failed with exit code {result.returncode}{detail}")
    raw_output = result.stdout.decode("utf-8", errors="surrogateescape")
    return [normalized for entry in raw_output.split("\0") if (normalized := _normalize_path(entry))]


def classify_changes(
    event: str,
    changed_files: list[str],
    *,
    full_matrix_label: bool = False,
) -> dict[str, str]:
    """Compute CI lane outputs for an event and list of changed POSIX paths."""
    paths = [normalized for raw in changed_files if (normalized := _normalize_path(raw))]
    full_run = event in {"push", "schedule"}

    docs_website = full_run or any(_is_docs_website(path) for path in paths)
    docs_contracts = full_run or any(_is_docs_contracts(path) for path in paths)
    python = full_run or any(_is_python_trigger(path) for path in paths)
    otel = full_run or any(_matches_any(path, OTEL_PATTERNS) for path in paths)
    skill_plugin = full_run or any(_matches_any(path, SKILL_PLUGIN_PATTERNS) for path in paths)
    release = full_run or any(_matches_any(path, RELEASE_PATTERNS) for path in paths)
    full_matrix = full_run or full_matrix_label or ("pyproject.toml" in paths)
    versions = FULL_PYTHON_VERSIONS if full_matrix else [PRIMARY_PYTHON_VERSION]

    return {
        "docs_website": _bool_str(docs_website),
        "docs_contracts": _bool_str(docs_contracts),
        "python": _bool_str(python),
        "otel": _bool_str(otel),
        "skill_plugin": _bool_str(skill_plugin),
        "release": _bool_str(release),
        "full_matrix": _bool_str(full_matrix),
        "python_versions": json.dumps(versions),
    }


def _resolve_changed_files(args: argparse.Namespace) -> list[str]:
    if args.files_file is not None:
        return read_files_list(args.files_file)
    if args.event in {"push", "schedule"} and args.git_diff_base is None:
        return []
    base_rev = args.git_diff_base if args.git_diff_base is not None else "HEAD^1"
    return git_diff_files(base_rev)


def _write_github_output(output_path: Path, outputs: dict[str, str]) -> None:
    lines = [f"{key}={value}\n" for key, value in outputs.items()]
    with output_path.open("a", encoding="utf-8") as handle:
        handle.writelines(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--event", required=True, help="GitHub event name (e.g. pull_request, push, schedule).")
    parser.add_argument(
        "--full-matrix-label",
        nargs="?",
        const=True,
        default=False,
        type=_parse_bool_flag,
        help="Whether the PR has the full-matrix label (optional true/false argument).",
    )
    source_group = parser.add_mutually_exclusive_group()
    source_group.add_argument("--files-file", type=Path, help="Read changed POSIX paths (one per line) from file.")
    source_group.add_argument(
        "--git-diff-base",
        default=None,
        help="Git revision to diff against HEAD when --files-file is omitted (defaults to HEAD^1 on pull_request).",
    )
    parser.add_argument("--github-output", type=Path, default=None, help="Optional GITHUB_OUTPUT file to append.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        changed_files = _resolve_changed_files(args)
        outputs = classify_changes(
            args.event,
            changed_files,
            full_matrix_label=bool(args.full_matrix_label),
        )
        if args.github_output is not None:
            _write_github_output(args.github_output, outputs)
    except (OSError, RuntimeError) as error:
        print(f"ci_changes: {error}", file=sys.stderr)
        return 1
    print(json.dumps(outputs, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

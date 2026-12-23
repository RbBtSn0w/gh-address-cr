#!/usr/bin/env python3
"""Publish idempotent Antigravity plugin snapshots to a dedicated Git branch."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

from packaging.version import Version

from scripts import build_antigravity_plugin as builder

DEFAULT_BRANCH = "antigravity-marketplace"
DEFAULT_REMOTE = "origin"
STABLE_VERSION_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+$")
COMMIT_AUTHOR_NAME = "github-actions[bot]"
COMMIT_AUTHOR_EMAIL = "41898282+github-actions[bot]@users.noreply.github.com"


def _git(args: list[str], *, cwd: Path, check: bool = True, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=merged_env,
        text=True,
        capture_output=True,
        check=check,
    )


def _snapshot_files(root: Path) -> dict[str, bytes]:
    """Return a mapping of POSIX relative paths to file bytes, excluding .git."""
    files: dict[str, bytes] = {}
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root)
        if ".git" in relative.parts or path.is_dir():
            continue
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"Unsupported non-regular file in snapshot: {relative.as_posix()}")
        files[relative.as_posix()] = path.read_bytes()
    return files


def _read_manifest_version(files: dict[str, bytes], *, label: str) -> Version:
    raw = files.get("plugin.json")
    if raw is None:
        raise ValueError(f"{label} is missing plugin.json")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"{label} has malformed plugin.json") from exc
    if not isinstance(data, dict) or not isinstance(data.get("version"), str):
        raise ValueError(f"{label} plugin.json is missing a string version")
    version_str = data["version"]
    if not STABLE_VERSION_RE.match(version_str):
        raise ValueError(f"{label} version must be X.Y.Z, got {version_str!r}")
    return Version(version_str)


def _decide_action(candidate_files: dict[str, bytes], remote_files: dict[str, bytes] | None) -> tuple[str, Version]:
    candidate_version = _read_manifest_version(candidate_files, label="candidate snapshot")
    if remote_files is None:
        return "create", candidate_version
    remote_version = _read_manifest_version(remote_files, label="remote snapshot")
    if candidate_version > remote_version:
        return "advance", candidate_version
    if candidate_version < remote_version:
        return "superseded", candidate_version
    if candidate_files == remote_files:
        return "noop", candidate_version
    raise ValueError(
        f"Divergent snapshot for version {candidate_version}: remote branch content does not match candidate"
    )


def _write_files(root: Path, files: dict[str, bytes]) -> None:
    for entry in list(root.iterdir()):
        if entry.name == ".git":
            continue
        if entry.is_dir() and not entry.is_symlink():
            for child in sorted(entry.rglob("*"), reverse=True):
                if child.is_dir() and not child.is_symlink():
                    child.rmdir()
                else:
                    child.unlink()
            entry.rmdir()
        else:
            entry.unlink()
    for rel_path, content in files.items():
        target = root / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)


def _remote_branch_exists(repo_root: Path, remote: str, branch: str) -> bool:
    result = _git(["ls-remote", "--heads", remote, f"refs/heads/{branch}"], cwd=repo_root)
    return bool(result.stdout.strip())


def _checkout_branch(work_dir: Path, remote_url: str, branch: str, *, exists: bool) -> None:
    _git(["init"], cwd=work_dir)
    _git(["remote", "add", "origin", remote_url], cwd=work_dir)
    if exists:
        _git(["fetch", "--depth=1", "origin", f"refs/heads/{branch}:refs/remotes/origin/{branch}"], cwd=work_dir)
        _git(["checkout", "-B", branch, f"refs/remotes/origin/{branch}"], cwd=work_dir)
    else:
        _git(["checkout", "--orphan", branch], cwd=work_dir)


def _commit_and_push(work_dir: Path, branch: str, version: Version, *, source_ref: str) -> str:
    _git(["add", "-A"], cwd=work_dir)
    env = {
        "GIT_AUTHOR_NAME": COMMIT_AUTHOR_NAME,
        "GIT_AUTHOR_EMAIL": COMMIT_AUTHOR_EMAIL,
        "GIT_COMMITTER_NAME": COMMIT_AUTHOR_NAME,
        "GIT_COMMITTER_EMAIL": COMMIT_AUTHOR_EMAIL,
    }
    message = f"chore(antigravity): publish plugin v{version}"
    if source_ref:
        message += f"\n\nSource ref: {source_ref}"
    _git(["commit", "-m", message], cwd=work_dir, env=env)
    commit_sha = _git(["rev-parse", "HEAD"], cwd=work_dir).stdout.strip()
    # Normal fast-forward push only; never force-push the marketplace branch.
    _git(["push", "origin", f"HEAD:refs/heads/{branch}"], cwd=work_dir)
    return commit_sha


def _verify_remote_tree(remote_url: Path | str, branch: str, expected_files: dict[str, bytes]) -> None:
    with tempfile.TemporaryDirectory() as verify_dir_raw:
        verify_dir = Path(verify_dir_raw) / "verify"
        verify_dir.mkdir()
        _git(["init"], cwd=verify_dir)
        _git(["remote", "add", "origin", str(remote_url)], cwd=verify_dir)
        _git(["fetch", "--depth=1", "origin", f"refs/heads/{branch}:refs/remotes/origin/{branch}"], cwd=verify_dir)
        _git(["checkout", "--detach", f"refs/remotes/origin/{branch}"], cwd=verify_dir)
        actual_files = _snapshot_files(verify_dir)
        if actual_files != expected_files:
            raise ValueError("Remote antigravity-marketplace branch readback does not match published payload")


def publish(
    payload_root: Path,
    *,
    repo_root: Path | None = None,
    remote: str = DEFAULT_REMOTE,
    branch: str = DEFAULT_BRANCH,
    source_ref: str = "",
    expected_version: str | None = None,
    dry_run: bool = False,
) -> dict[str, object]:
    """Publish a validated Antigravity plugin payload to the target branch."""
    if not payload_root.is_dir():
        raise ValueError(f"Plugin payload directory does not exist: {payload_root}")
    root = repo_root or Path.cwd()
    remote_url = _git(["remote", "get-url", remote], cwd=root).stdout.strip()
    candidate_files = _snapshot_files(payload_root)
    candidate_version = _read_manifest_version(candidate_files, label="candidate snapshot")
    if expected_version is not None:
        if not STABLE_VERSION_RE.match(expected_version):
            raise ValueError(f"expected_version must be X.Y.Z, got {expected_version!r}")
        if str(candidate_version) != expected_version:
            raise ValueError(
                f"Manifest version ({candidate_version}) does not match expected release version ({expected_version})"
            )
    builder.validate_payload(payload_root, expected_version=str(candidate_version))

    branch_exists = _remote_branch_exists(root, remote, branch)
    with tempfile.TemporaryDirectory() as temp_dir_raw:
        work_dir = Path(temp_dir_raw) / "publish"
        work_dir.mkdir()
        _checkout_branch(work_dir, remote_url, branch, exists=branch_exists)
        remote_files = _snapshot_files(work_dir) if branch_exists else None
        action, version = _decide_action(candidate_files, remote_files)

        result: dict[str, object] = {
            "branch": branch,
            "version": str(version),
            "action": action,
            "published": False,
        }
        if action in {"noop", "superseded"} or dry_run:
            return result

        _write_files(work_dir, candidate_files)
        commit_sha = _commit_and_push(work_dir, branch, version, source_ref=source_ref)
        _verify_remote_tree(remote_url, branch, candidate_files)
        result["published"] = True
        result["commit"] = commit_sha
        return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Publish Antigravity plugin payload to a dedicated Git branch.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    publish_parser = subparsers.add_parser("publish", help="Publish a built payload directory.")
    publish_parser.add_argument("--payload", type=Path, required=True, help="Path to built Antigravity plugin directory.")
    publish_parser.add_argument("--remote", default=DEFAULT_REMOTE, help="Git remote name (default: origin).")
    publish_parser.add_argument("--branch", default=DEFAULT_BRANCH, help=f"Target branch (default: {DEFAULT_BRANCH}).")
    publish_parser.add_argument("--source-ref", default="", help="Optional source tag/ref recorded in commit message.")
    publish_parser.add_argument("--expected-version", help="Require plugin.json version to equal this X.Y.Z version.")
    publish_parser.add_argument("--dry-run", action="store_true", help="Compute action without pushing.")

    args = parser.parse_args(argv)
    if args.command == "publish":
        result = publish(
            args.payload.resolve(),
            remote=args.remote,
            branch=args.branch,
            source_ref=args.source_ref,
            expected_version=args.expected_version,
            dry_run=args.dry_run,
        )
        print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

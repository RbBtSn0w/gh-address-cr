#!/usr/bin/env python3
"""Build the Antigravity plugin payload for gh-address-cr."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import tempfile
import zipfile
from pathlib import Path

from scripts import build_plugin_payload as codex_builder

ROOT = Path(__file__).resolve().parents[1]
ASSETS_ROOT = ROOT / "assets" / "plugin"
LICENSE_PATH = ROOT / "LICENSE"
DEFAULT_OUTPUT_ROOT = ROOT / "dist" / "antigravity-plugin" / "gh-address-cr"
STABLE_VERSION_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+$")

ALLOWED_TOP_LEVEL_KEYS = {
    "name",
    "displayName",
    "version",
    "description",
    "author",
    "homepage",
    "repository",
    "logo",
    "suggestedPrompts",
    "disabled",
}
REQUIRED_TOP_LEVEL_KEYS = {
    "name",
    "displayName",
    "version",
    "description",
    "author",
    "logo",
    "suggestedPrompts",
}

README_TEMPLATE = """# GH Address CR

Deterministic PR review-resolution control plane for AI coding agents.

This plugin packages the `gh-address-cr` skill adapter for Antigravity. The
skill delegates session state, intake routing, GitHub side effects, reply
evidence, leases, and `final-gate` truth to the deterministic `gh-address-cr`
runtime CLI.

## Runtime prerequisite

This plugin does not bundle or upgrade the Python runtime CLI. Install it
separately:

```bash
pipx install gh-address-cr
```

To upgrade an existing installation:

```bash
pipx upgrade gh-address-cr
```

## Example prompts

- Use GH Address CR to handle this PR review.
- Run final-gate proof for this pull request.
- Resolve stale PR review threads safely.

## Links

- Repository: https://github.com/RbBtSn0w/gh-address-cr
- Privacy: https://github.com/RbBtSn0w/gh-address-cr/blob/main/PRIVACY.md
- Terms: https://github.com/RbBtSn0w/gh-address-cr/blob/main/TERMS.md
"""


def manifest(pyproject_path: Path | None = None, *, version: str | None = None) -> dict[str, object]:
    """Return the Antigravity plugin.json manifest derived from repository metadata."""
    resolved_version = codex_builder.pyproject_version(pyproject_path) if version is None else version
    if version is not None and (not isinstance(resolved_version, str) or not STABLE_VERSION_RE.fullmatch(resolved_version)):
        raise ValueError(f"Antigravity plugin version must match X.Y.Z, got {resolved_version!r}")
    return {
        "name": "gh-address-cr",
        "displayName": "GH Address CR",
        "version": resolved_version,
        "description": "Deterministic PR review-resolution control plane for AI coding agents.",
        "author": {
            "name": "rbbtsn0w",
            "url": "https://github.com/RbBtSn0w",
        },
        "homepage": "https://github.com/RbBtSn0w/gh-address-cr",
        "repository": "https://github.com/RbBtSn0w/gh-address-cr",
        "logo": "assets/logo.png",
        "suggestedPrompts": [
            "Use GH Address CR to handle this PR review.",
            "Run final-gate proof for this pull request.",
            "Resolve stale PR review threads safely.",
        ],
    }


def validate_manifest_structure(root: dict[str, object], expected_version: str) -> None:
    """Validate that plugin.json matches the Antigravity manifest contract."""
    keys = set(root.keys())
    unknown = keys - ALLOWED_TOP_LEVEL_KEYS
    if unknown:
        raise ValueError(f"Unsupported top-level fields in Antigravity plugin.json: {sorted(unknown)}")
    missing = REQUIRED_TOP_LEVEL_KEYS - keys
    if missing:
        raise ValueError(f"Missing required fields in Antigravity plugin.json: {sorted(missing)}")
    if root.get("name") != "gh-address-cr" or root.get("version") != expected_version:
        raise ValueError("Antigravity plugin manifest identity or version does not match the expected contract")
    for field in ("displayName", "description", "logo"):
        if not isinstance(root.get(field), str) or not str(root[field]).strip():
            raise ValueError(f"Antigravity plugin manifest field '{field}' must be a non-empty string")
    logo = str(root["logo"])
    if logo.startswith(("/", "~", "./", "../")) or ":" in logo:
        raise ValueError("Antigravity plugin logo must be a clean relative asset path")
    prompts = root.get("suggestedPrompts")
    if (
        not isinstance(prompts, list)
        or not (1 <= len(prompts) <= 3)
        or not all(isinstance(item, str) and item.strip() for item in prompts)
    ):
        raise ValueError("Antigravity plugin suggestedPrompts must contain 1 to 3 non-empty strings")


def write_logo(assets_dir: Path, assets_root: Path | None = None) -> None:
    """Copy the square source logo PNG byte-for-byte."""
    source = (assets_root or ASSETS_ROOT) / "logo.png"
    if source.is_symlink() or not source.is_file():
        raise ValueError("Plugin logo asset must be a regular file, not a symlink")
    assets_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, assets_dir / "logo.png")


def write_license(destination: Path, license_path: Path | None = None) -> None:
    """Copy the repository LICENSE file byte-for-byte into the plugin bundle."""
    source = license_path or LICENSE_PATH
    if source.is_symlink() or not source.is_file():
        raise ValueError("Plugin LICENSE must be a regular file, not a symlink")
    shutil.copyfile(source, destination / "LICENSE")


def _validate_payload_files(payload_root: Path) -> None:
    """Validate that the payload contains only expected, safe regular files."""
    if payload_root.is_symlink():
        raise ValueError("Symlinks are not allowed in plugin payloads")
    for path in sorted(payload_root.rglob("*")):
        if path.is_symlink():
            raise ValueError("Symlinks are not allowed in plugin payloads")
        if path.is_dir():
            continue
        if not path.is_file():
            raise ValueError("Plugin payload members must be regular files")
        relative = path.relative_to(payload_root).as_posix()
        if relative in {"plugin.json", "README.md", "LICENSE"} or relative.startswith("skills/gh-address-cr/"):
            if path.suffix in codex_builder.TEXT_SUFFIXES:
                codex_builder.validate_text(path)
        elif relative != "assets/logo.png":
            raise ValueError(f"Unexpected file outside the Antigravity plugin payload boundary: {relative}")


def validate_payload(
    payload_root: Path,
    *,
    pyproject_path: Path | None = None,
    expected_version: str | None = None,
) -> None:
    """Reject unsafe files and invalid manifests in the Antigravity plugin bundle."""
    _validate_payload_files(payload_root)

    manifest_path = payload_root / "plugin.json"
    if not manifest_path.is_file():
        raise ValueError("Missing plugin.json in Antigravity plugin payload")
    root = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(root, dict):
        raise ValueError("Antigravity plugin.json must be a JSON object")
    version = codex_builder.pyproject_version(pyproject_path) if expected_version is None else expected_version
    validate_manifest_structure(root, version)
    if root != manifest(pyproject_path, version=expected_version):
        raise ValueError("Antigravity plugin manifest does not match the generated contract")
    if not (payload_root / str(root["logo"])).is_file():
        raise ValueError("Missing Antigravity plugin logo file")
    if not (payload_root / "README.md").is_file():
        raise ValueError("Missing README.md in Antigravity plugin payload")
    if not (payload_root / "LICENSE").is_file():
        raise ValueError("Missing LICENSE in Antigravity plugin payload")
    if not (payload_root / "skills" / "gh-address-cr" / "SKILL.md").is_file():
        raise ValueError("Antigravity plugin skill payload was not generated")


def build_payload(
    destination: Path,
    *,
    source_root: Path | None = None,
    pyproject_path: Path | None = None,
    assets_root: Path | None = None,
    license_path: Path | None = None,
    version: str | None = None,
) -> None:
    """Assemble and validate the Antigravity plugin payload directory."""
    destination.mkdir(parents=True, exist_ok=True)
    codex_builder.copy_skill_payload(destination / "skills" / "gh-address-cr", source_root)
    write_logo(destination / "assets", assets_root)
    write_license(destination, license_path)
    (destination / "README.md").write_text(README_TEMPLATE, encoding="utf-8")
    (destination / "plugin.json").write_text(
        json.dumps(manifest(pyproject_path, version=version), indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    validate_payload(destination, pyproject_path=pyproject_path, expected_version=version)


def write_archive(
    payload_root: Path,
    archive_path: Path,
    *,
    pyproject_path: Path | None = None,
    expected_version: str | None = None,
) -> None:
    """Write a deterministic ZIP archive with a gh-address-cr enclosing directory."""
    validate_payload(payload_root, pyproject_path=pyproject_path, expected_version=expected_version)
    codex_builder.validate_output_path(archive_path)
    if archive_path.resolve().is_relative_to(payload_root.resolve()) or archive_path.is_symlink():
        raise ValueError("Archive must be outside the plugin payload and not a symlink")
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_STORED) as archive:
        for path in sorted(payload_root.rglob("*")):
            if not path.is_file():
                continue
            info = zipfile.ZipInfo("gh-address-cr/" + path.relative_to(payload_root).as_posix(), (1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            archive.writestr(info, path.read_bytes())


def _validate_no_input_overlap(target: Path, inputs: list[Path], *, label: str) -> None:
    """Reject output or archive paths that would delete or overwrite an input path."""
    resolved_target = target.resolve()
    for raw_input in inputs:
        resolved_input = raw_input.resolve()
        if resolved_target.is_relative_to(resolved_input) or resolved_input.is_relative_to(resolved_target):
            raise ValueError(f"{label} path must not overlap with input path: {raw_input}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build the gh-address-cr Antigravity plugin payload.")
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT_ROOT,
        help="Directory where the Antigravity plugin payload should be generated.",
    )
    parser.add_argument("--check", action="store_true", help="Verify the Antigravity plugin payload can be generated.")
    parser.add_argument("--archive", type=Path, help="Write a deterministic ZIP archive of the plugin payload.")
    parser.add_argument("--source-root", type=Path, help="Skill directory to copy (defaults to repository skill/).")
    parser.add_argument(
        "--assets-root", type=Path, help="Assets directory containing logo.png (defaults to assets/plugin/)."
    )
    parser.add_argument("--license", type=Path, dest="license_path", help="LICENSE file to copy (defaults to LICENSE).")
    parser.add_argument("--version", help="Explicit plugin version override (defaults to pyproject.toml version).")
    args = parser.parse_args(argv)
    if args.check and args.archive:
        parser.error("--check cannot be combined with --archive")

    source_root = codex_builder.output_path(args.source_root) if args.source_root else None
    assets_root = codex_builder.output_path(args.assets_root) if args.assets_root else None
    license_path = codex_builder.output_path(args.license_path) if args.license_path else None
    selected_inputs = [
        source_root or codex_builder.SKILL_ROOT,
        assets_root or ASSETS_ROOT,
        license_path or LICENSE_PATH,
    ]
    destination = codex_builder.output_path(args.output)
    archive_path = codex_builder.output_path(args.archive) if args.archive else None
    if not args.check:
        codex_builder.validate_output_path(destination)
        _validate_no_input_overlap(destination, selected_inputs, label="Output")
        if archive_path:
            codex_builder.validate_output_path(archive_path)
            _validate_no_input_overlap(archive_path, selected_inputs, label="Archive")
            if archive_path.resolve().is_relative_to(destination.resolve()) or archive_path.is_symlink():
                raise ValueError("Archive must be outside the plugin payload and not a symlink")

    with tempfile.TemporaryDirectory() as temp_dir:
        expected_root = Path(temp_dir) / "gh-address-cr"
        build_payload(
            expected_root,
            source_root=source_root,
            assets_root=assets_root,
            license_path=license_path,
            version=args.version,
        )
        if args.check:
            print("antigravity plugin payload can be generated")
            return 0

        if destination.exists():
            shutil.rmtree(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(expected_root, destination)
        if archive_path:
            write_archive(destination, archive_path, expected_version=args.version)
        display_path = destination.relative_to(ROOT) if destination.is_relative_to(ROOT) else destination
        print(f"built antigravity plugin payload at {display_path}")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())

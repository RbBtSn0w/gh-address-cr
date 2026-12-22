"""Build identity and reviewer evidence for the exact PR wheel."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import tomllib
from collections.abc import Iterable
from email.parser import BytesParser
from pathlib import Path
from zipfile import ZipFile

from packaging.utils import canonicalize_name, parse_wheel_filename
from packaging.version import Version

from scripts.release import homebrew_support as shared

PACKAGE = "gh-address-cr"
RELEASE_TAG = "pr-preview"
SKILL_NOTE_MARKER = "<!-- pr-skill-note -->"
PREVIEW_WHEEL_RE = re.compile(
    r"^gh_address_cr-(?:[0-9]+!)?[0-9]+(?:\.[0-9]+)+a([1-9][0-9]*)\.dev[0-9]+-py3-none-any\.whl$"
)


STABLE_TAG_RE = re.compile(r"^v([0-9]+\.[0-9]+\.[0-9]+)$")
_DEV_SCRIPT_NAME = "gh-address-cr-dev"
_PRIMARY_SCRIPT_LINE = 'gh-address-cr = "gh_address_cr.__main__:main"'
_DEV_SCRIPT_LINE = f'{_DEV_SCRIPT_NAME} = "gh_address_cr.__main__:main"'


def _git_stable_tags(repo_dir: Path) -> list[str]:
    result = subprocess.run(
        ["git", "tag", "-l", "v*"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return []
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def resolve_base_version(manifest_version: str, stable_tags: Iterable[str]) -> str:
    manifest_parsed = Version(manifest_version)
    manifest_release = Version(".".join(map(str, manifest_parsed.release)))
    parsed_tags: list[Version] = []
    for tag in stable_tags:
        if match := STABLE_TAG_RE.fullmatch(tag.strip()):
            parsed_tags.append(Version(match.group(1)))
    if not parsed_tags:
        return manifest_version
    latest_tag = max(parsed_tags)
    if latest_tag >= manifest_release:
        parts = list(latest_tag.release)
        parts[-1] += 1
        epoch = f"{manifest_parsed.epoch}!" if manifest_parsed.epoch else ""
        return f"{epoch}{'.'.join(map(str, parts))}"
    return manifest_version


def add_dev_entrypoint(pyproject: Path) -> None:
    text = pyproject.read_text(encoding="utf-8")
    if _DEV_SCRIPT_LINE in text:
        return
    if re.search(rf"^{re.escape(_DEV_SCRIPT_NAME)}\s*=", text, flags=re.MULTILINE):
        raise ValueError(f"Unexpected {_DEV_SCRIPT_NAME} entrypoint already present")
    updated, count = re.subn(
        rf"^{re.escape(_PRIMARY_SCRIPT_LINE)}$",
        f"{_PRIMARY_SCRIPT_LINE}\n{_DEV_SCRIPT_LINE}",
        text,
        flags=re.MULTILINE,
    )
    if count != 1:
        raise ValueError(f"Expected exactly one '{_PRIMARY_SCRIPT_LINE}' entry in {pyproject}")
    pyproject.write_text(updated, encoding="utf-8")


def version_for(base: str, pr: str, head: str, run_id: str, attempt: str) -> str:
    if (
        not re.fullmatch(r"[1-9][0-9]*", pr)
        or not re.fullmatch(r"[1-9][0-9]*", run_id)
        or not re.fullmatch(r"[1-9][0-9]*", attempt)
        or not re.fullmatch(r"[a-f0-9]{40}", head)
    ):
        raise ValueError("Invalid PR identity")
    parsed = Version(base)
    release = ".".join(map(str, parsed.release))
    epoch = f"{parsed.epoch}!" if parsed.epoch else ""
    return str(Version(f"{epoch}{release}a{pr}.dev{run_id}{int(attempt):02d}"))


def check_wheel(wheel: Path, expected: str) -> None:
    name, version, _, _ = parse_wheel_filename(wheel.name)
    if name != PACKAGE or str(version) != expected:
        raise ValueError("Wheel filename does not match the distribution or expected version")
    with ZipFile(wheel) as archive:
        [metadata] = [entry for entry in archive.namelist() if entry.endswith(".dist-info/METADATA")]
        fields = BytesParser().parsebytes(archive.read(metadata), headersonly=True)
    if canonicalize_name(fields["Name"] or "") != PACKAGE or fields["Version"] != expected:
        raise ValueError("Wheel METADATA does not match the distribution or expected version")


def checksum(wheel: Path) -> str:
    with wheel.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def seal(directory: Path, version: str, identity: dict[str, str]) -> dict[str, str]:
    [wheel] = directory.glob("*.whl")
    check_wheel(wheel, version)
    receipt = {
        **identity,
        "name": PACKAGE,
        "version": version,
        "file": wheel.name,
        "sha256": checksum(wheel),
    }
    (directory / "receipt.json").write_text(json.dumps(receipt, indent=2) + "\n")
    (directory / "SHA256SUMS").write_text(f"{receipt['sha256']}  {wheel.name}\n")
    return receipt


def verify(directory: Path, expected: dict[str, str]) -> dict[str, str]:
    receipt = json.loads((directory / "receipt.json").read_text())
    if any(receipt[key] != value for key, value in expected.items()) or receipt["name"] != PACKAGE:
        raise ValueError("PR wheel receipt does not match the expected source")
    if version_for(receipt["version"], receipt["pr"], receipt["head"], receipt["runId"], receipt["attempt"]) != receipt["version"]:
        raise ValueError("Wheel version does not match the PR and commit in the receipt")
    [wheel] = directory.glob("*.whl")
    if wheel.name != receipt["file"] or checksum(wheel) != receipt["sha256"]:
        raise ValueError("Wheel filename or SHA-256 does not match the receipt")
    if (directory / "SHA256SUMS").read_text() != f"{receipt['sha256']}  {wheel.name}\n":
        raise ValueError("Checksum file does not match the receipt")
    check_wheel(wheel, receipt["version"])
    return receipt


def skill_note(pr: str) -> str:
    if not re.fullmatch(r"[1-9][0-9]*", pr):
        raise ValueError("Invalid PR number")
    return (
        "> **Skill changes included:** This PR also modifies `skill/`. "
        "To test the matching skill payload alongside this CLI, check out the PR locally:\n"
        ">\n"
        "> ```bash\n"
        f"> gh pr checkout {pr}\n"
        "> # If testing the Codex plugin:\n"
        "> python3 scripts/build_plugin_payload.py --output dist/plugin/gh-address-cr\n"
        "> ```"
    )


def _checksum_pipe(digest: str, path_expr: str) -> str:
    return (
        f"printf '%s  %s\\n' '{digest}' \"{path_expr}\" | "
        "(if command -v sha256sum >/dev/null 2>&1; then sha256sum -c -; else shasum -a 256 -c -; fi)"
    )


def _release_card(
    meta: str,
    version: str,
    download_url: str,
    artifact_url: str,
    repository: str,
    artifact: str,
    attempt: str,
    wheel: str,
    digest: str,
    skill_section: str,
) -> str:
    verify_cmd = _checksum_pipe(digest, f"$preview_dir/{wheel}")
    return f"""## PR Preview · `{PACKAGE} {version}`

{meta} · Expires in 14 days

### Quick try (zero-install, isolated)

```bash
uvx --python 3.12 --from "{download_url}" gh-address-cr --version
```

### Install for PR dogfooding

```bash
uv tool install --force --python 3.12 "{download_url}"
gh-address-cr-dev --version
```

Use `gh-address-cr-dev` to run this preview alongside a Homebrew-installed `gh-address-cr` without PATH shadowing (or run `hash -r` / `rehash` and check `which gh-address-cr`).
{skill_section}
<details>
<summary>Other installers &amp; SHA-256 verification</summary>

**pipx** (isolated run):

```bash
pipx run --spec "{download_url}" gh-address-cr --version
```

**pip** (fresh venv, enforces `#sha256=`):

```bash
(
  preview_dir="$(mktemp -d)" &&
  trap 'rm -rf "$preview_dir"' EXIT &&
  python3 -m venv "$preview_dir/venv" &&
  "$preview_dir/venv/bin/python" -m pip install "{download_url}#sha256={digest}" &&
  "$preview_dir/venv/bin/gh-address-cr" --version
)
```

**Manual Actions artifact ZIP verification** ([Download ZIP]({artifact_url}), 14-day retention):

```bash
(
  preview_dir="$(mktemp -d)" &&
  trap 'rm -rf "$preview_dir"' EXIT &&
  gh api repos/{repository}/actions/artifacts/{artifact}/zip > "$preview_dir/preview.zip" &&
  unzip -q "$preview_dir/preview.zip" -d "$preview_dir" &&
  {verify_cmd} &&
  uvx --python 3.12 --from "$preview_dir/{wheel}" gh-address-cr --version
)
```

SHA-256: `{digest}` · packaging attempt `{attempt}` · artifact `{artifact}`

</details>

<details>
<summary>Switch back to stable / clean up</summary>

```bash
uv tool install --force gh-address-cr
# or remove completely:
uv tool uninstall gh-address-cr
```

</details>
"""


def card(
    receipt: dict[str, str],
    repository: str,
    artifact: str,
    *,
    download_url: str | None = None,
    skill_changed: bool = False,
    include_skill_marker: bool = False,
) -> str:
    sha, pr, version, run, attempt, wheel, digest = (
        receipt[key] for key in ("head", "pr", "version", "runId", "attempt", "file", "sha256")
    )
    source = f"https://github.com/{repository}"
    checks = receipt.get("ciRunId")
    check_link = f" · [Python CI]({source}/actions/runs/{checks})" if checks else ""
    meta = f"Commit [`{sha[:7]}`]({source}/commit/{sha}){check_link} · [Preview run {run}]({source}/actions/runs/{run})"
    artifact_url = f"{source}/actions/runs/{run}/artifacts/{artifact}"
    if download_url is not None:
        if include_skill_marker:
            skill_section = f"\n{SKILL_NOTE_MARKER}\n"
        elif skill_changed:
            skill_section = f"\n{skill_note(pr)}\n"
        else:
            skill_section = ""
        return _release_card(
            meta, version, download_url, artifact_url, repository, artifact, attempt, wheel, digest, skill_section
        )
    verify_cmd = _checksum_pipe(digest, f"$preview_dir/{wheel}")
    return f"""## PR Preview · `{PACKAGE} {version}`

{meta} · packaging attempt `{attempt}` · artifact `{artifact}`

### Try this exact wheel

[Download the ZIP]({artifact_url}) (14-day retention). Sign in to GitHub with repository access. Requires Python 3.12 or newer.

```bash
(
  preview_dir="$(mktemp -d)" &&
  trap 'rm -rf "$preview_dir"' EXIT &&
  gh api repos/{repository}/actions/artifacts/{artifact}/zip > "$preview_dir/preview.zip" &&
  unzip -q "$preview_dir/preview.zip" -d "$preview_dir" &&
  {verify_cmd} &&
  if command -v uvx >/dev/null 2>&1; then
    uvx --python 3.12 --from "$preview_dir/{wheel}" gh-address-cr --version
  else
    python3 -m venv "$preview_dir/venv" &&
    "$preview_dir/venv/bin/python" -m pip install "$preview_dir/{wheel}" &&
    "$preview_dir/venv/bin/gh-address-cr" --version
  fi
)
```

SHA-256: `{digest}`
"""


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command", choices=("version", "seal", "verify", "card", "skill-note", "add-dev-entrypoint")
    )
    parser.add_argument("directory", type=Path)
    parser.add_argument("--version")
    parser.add_argument("--pyproject", type=Path, default=Path("pyproject.toml"))
    parser.add_argument("--release-tag")
    parser.add_argument("--skill-changed", action="store_true")
    parser.add_argument("--skill-marker", action="store_true")
    args = parser.parse_args()
    shared.add_current_span_event("release.phase.started", {"release.phase": args.command})
    identity = {
        "pr": os.environ["PR_NUMBER"],
        "head": os.environ["PR_HEAD"],
        "runId": os.environ["GITHUB_RUN_ID"],
        "attempt": os.environ["GITHUB_RUN_ATTEMPT"],
    }
    if checks_run_id := os.environ.get("CHECKS_RUN_ID"):
        if not re.fullmatch(r"[1-9][0-9]*", checks_run_id):
            raise ValueError("Invalid Python CI run ID")
        identity["ciRunId"] = checks_run_id
    if args.command == "version":
        manifest = tomllib.loads(args.pyproject.read_text())
        base = resolve_base_version(manifest["project"]["version"], _git_stable_tags(Path.cwd()))
        print(
            version_for(base, identity["pr"], identity["head"], identity["runId"], identity["attempt"])
        )
    elif args.command == "add-dev-entrypoint":
        add_dev_entrypoint(args.pyproject)
    elif args.command == "seal":
        seal(args.directory, args.version, identity)
    elif args.command == "skill-note":
        print(skill_note(identity["pr"]))
    else:
        receipt = verify(args.directory, identity)
        if args.command == "card":
            repository = os.environ["GITHUB_REPOSITORY"]
            download_url = (
                f"https://github.com/{repository}/releases/download/{args.release_tag}/{receipt['file']}"
                if args.release_tag
                else None
            )
            print(
                card(
                    receipt,
                    repository,
                    os.environ["ARTIFACT_ID"],
                    download_url=download_url,
                    skill_changed=args.skill_changed,
                    include_skill_marker=args.skill_marker,
                ),
                end="",
            )
    shared.add_current_span_event("release.phase.completed", {"release.phase": args.command})
    return 0


if __name__ == "__main__":
    raise SystemExit(shared.traced_main(main))

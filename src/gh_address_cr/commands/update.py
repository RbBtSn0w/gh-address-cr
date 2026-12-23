from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path
from typing import Any

from gh_address_cr import __version__
from gh_address_cr.commands.common import root_passthrough_args, write_json_summary
from gh_address_cr.core.command_runner import run_cmd
from gh_address_cr.otel_tracing import add_current_span_event

UPDATE_TIMEOUT_SECONDS = 120.0
_PACKAGE_NAME = "gh-address-cr"
_UV_UPGRADE_CMD = ("uv", "tool", "upgrade", _PACKAGE_NAME)
_UV_REINSTALL_STABLE_CMD = ("uv", "tool", "install", "--force", _PACKAGE_NAME)


@dataclass(frozen=True)
class InstallSource:
    kind: str
    managed_by_uv_tool: bool
    upgrade_command: tuple[str, ...]
    display_command: str
    hint: str | None = None


def _read_direct_url_text() -> str | None:
    try:
        return metadata.distribution(_PACKAGE_NAME).read_text("direct_url.json")
    except (metadata.PackageNotFoundError, OSError):
        return None


def _parse_direct_url(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _has_consecutive_parts(path: Path, seq: tuple[str, ...]) -> bool:
    parts = path.parts
    width = len(seq)
    return any(parts[index : index + width] == seq for index in range(len(parts) - width + 1))


def _is_uv_tool_prefix(prefix: Path, uv_tool_dir: str | None) -> bool:
    if uv_tool_dir:
        try:
            if prefix.parent == Path(uv_tool_dir).expanduser().resolve():
                return True
        except OSError:
            pass
    if _has_consecutive_parts(prefix, ("uv", "tools", _PACKAGE_NAME)):
        return True
    return prefix.name == _PACKAGE_NAME and prefix.parent.name == "tools" and "uv" in prefix.parts


def _is_homebrew_path(path: Path) -> bool:
    return "Cellar" in path.parts and _PACKAGE_NAME in path.parts


def _is_pipx_prefix(prefix: Path) -> bool:
    if _has_consecutive_parts(prefix, ("pipx", "venvs", _PACKAGE_NAME)):
        return True
    return prefix.name == _PACKAGE_NAME and "pipx" in prefix.parts


def detect_install_source(
    *,
    prefix: Path | None = None,
    executable: Path | None = None,
    direct_url_text: str | None = None,
    uv_tool_dir: str | None = None,
) -> InstallSource:
    resolved_prefix = Path(sys.prefix if prefix is None else prefix).resolve()
    resolved_executable = Path(sys.executable if executable is None else executable).resolve()
    raw_direct_url = _read_direct_url_text() if direct_url_text is None else direct_url_text
    direct_url = _parse_direct_url(raw_direct_url)
    raw_dir_info = direct_url.get("dir_info")
    dir_info: dict[str, Any] = raw_dir_info if isinstance(raw_dir_info, dict) else {}
    if dir_info.get("editable") is True:
        return InstallSource(
            kind="editable",
            managed_by_uv_tool=False,
            upgrade_command=(),
            display_command="git pull && scripts/dev_setup.sh",
            hint="Editable source checkout detected; update via git instead of overwriting the checkout.",
        )

    effective_uv_tool_dir = os.environ.get("UV_TOOL_DIR") if uv_tool_dir is None else uv_tool_dir
    if _is_uv_tool_prefix(resolved_prefix, effective_uv_tool_dir):
        direct_target = direct_url.get("url")
        cmd: tuple[str, ...]
        if isinstance(direct_target, str) and direct_target.strip():
            # Direct-URL installs (e.g. PR preview wheels) stay pinned on `uv tool upgrade`;
            # reinstall the package name so `update` cleanly returns to the latest stable release.
            cmd = _UV_REINSTALL_STABLE_CMD
        else:
            cmd = _UV_UPGRADE_CMD
        return InstallSource(
            kind="uv_tool",
            managed_by_uv_tool=True,
            upgrade_command=cmd,
            display_command=" ".join(cmd),
        )

    if _is_homebrew_path(resolved_prefix) or _is_homebrew_path(resolved_executable):
        return InstallSource(
            kind="homebrew",
            managed_by_uv_tool=False,
            upgrade_command=(),
            display_command="brew upgrade gh-address-cr",
            hint=(
                "Installed via Homebrew. Run `brew upgrade gh-address-cr`, or switch to uv "
                "(`brew uninstall gh-address-cr && uv tool install gh-address-cr`)."
            ),
        )

    if _is_pipx_prefix(resolved_prefix):
        return InstallSource(
            kind="pipx",
            managed_by_uv_tool=False,
            upgrade_command=(),
            display_command="pipx upgrade gh-address-cr",
            hint="Installed via pipx. Run `pipx upgrade gh-address-cr`.",
        )

    return InstallSource(
        kind="pip_venv",
        managed_by_uv_tool=False,
        upgrade_command=(),
        display_command="python3 -m pip install --upgrade gh-address-cr",
        hint="Run `python3 -m pip install --upgrade gh-address-cr` in the active environment.",
    )


def _emit_summary(payload: dict[str, Any], *, human: bool) -> None:
    if not human:
        write_json_summary(payload)
        return
    status = payload["status"]
    source = payload["install_source"]
    version = payload["current_version"]
    command = payload["command"]
    lines = [f"gh-address-cr {version} ({source}): {status}"]
    if hint := payload.get("hint"):
        lines.append(str(hint))
    elif command:
        lines.append(f"Command: {command}")
    if stderr := payload.get("stderr"):
        lines.append(str(stderr))
    sys.stdout.write("\n".join(lines) + "\n")


def _parse_update_flags(passthrough: list[str]) -> tuple[bool, bool, bool, str | None]:
    check_only = False
    human = False
    machine = False
    for token in passthrough:
        if token == "--check":
            check_only = True
        elif token == "--human":
            human = True
        elif token == "--machine":
            machine = True
        else:
            return check_only, human, machine, token
    return check_only, human, machine, None


def handle_update_command(args: argparse.Namespace) -> int:
    passthrough = root_passthrough_args(args)
    check_only, inline_human, inline_machine, unknown = _parse_update_flags(passthrough)
    if unknown is not None:
        print(
            f"Unsupported argument for update: {unknown}. Supported flags: --check, --human, --machine.",
            file=sys.stderr,
        )
        return 2
    use_human = bool(args.human or inline_human)
    use_machine = bool(args.machine or inline_machine)
    if use_human and use_machine:
        print("--machine and --human are mutually exclusive.", file=sys.stderr)
        return 2

    source = detect_install_source()
    add_current_span_event("update.install_source_detected", {"gh_address_cr.install_source": source.kind})
    payload: dict[str, Any] = {
        "install_source": source.kind,
        "current_version": __version__,
        "command": source.display_command,
        "managed_by_uv_tool": source.managed_by_uv_tool,
    }
    if source.hint:
        payload["hint"] = source.hint

    if check_only:
        payload["status"] = "CHECK_ONLY"
        payload["reason_code"] = "UPDATE_CHECK_ONLY"
        _emit_summary(payload, human=use_human)
        return 0

    if not source.managed_by_uv_tool:
        payload["status"] = "MANUAL_REQUIRED"
        payload["reason_code"] = "EXTERNAL_PACKAGE_MANAGER"
        _emit_summary(payload, human=use_human)
        return 2

    if shutil.which("uv") is None:
        payload["status"] = "FAILED"
        payload["reason_code"] = "UV_NOT_FOUND"
        payload["hint"] = "Install `uv` first or run the upgrade command manually."
        _emit_summary(payload, human=use_human)
        return 1

    result = run_cmd(list(source.upgrade_command), timeout=UPDATE_TIMEOUT_SECONDS)
    if result.returncode == 0:
        payload["status"] = "UPDATED"
        payload["reason_code"] = "UPDATE_COMPLETED"
        _emit_summary(payload, human=use_human)
        return 0

    payload["status"] = "FAILED"
    payload["reason_code"] = "UPDATE_COMMAND_FAILED"
    err = (result.stderr or result.stdout or "").strip()
    if err:
        payload["stderr"] = err
    _emit_summary(payload, human=use_human)
    return 1

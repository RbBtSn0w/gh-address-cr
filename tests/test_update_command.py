"""Unit and CLI contract tests for `gh-address-cr update`."""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from opentelemetry.trace import SpanKind

from gh_address_cr import __version__
from gh_address_cr.commands.update import InstallSource, detect_install_source
from tests.helpers import run_cli_under_memory_exporter


class UpdateCommandTests(unittest.TestCase):
    def test_detect_install_source_variants(self):
        uv_prefix = Path("/Users/example/.local/share/uv/tools/gh-address-cr")
        uv_source = detect_install_source(prefix=uv_prefix, executable=uv_prefix / "bin/python", direct_url_text="")
        self.assertEqual(uv_source.kind, "uv_tool")
        self.assertTrue(uv_source.managed_by_uv_tool)
        self.assertEqual(uv_source.upgrade_command, ("uv", "tool", "upgrade", "gh-address-cr"))

        uv_direct = detect_install_source(
            prefix=uv_prefix,
            executable=uv_prefix / "bin/python",
            direct_url_text=json.dumps({"url": "https://example.invalid/gh_address_cr-3.25.1a1.dev1-py3-none-any.whl"}),
        )
        self.assertEqual(uv_direct.kind, "uv_tool")
        self.assertTrue(uv_direct.managed_by_uv_tool)
        self.assertEqual(uv_direct.upgrade_command, ("uv", "tool", "install", "--force", "gh-address-cr"))

        brew_prefix = Path("/opt/homebrew/Cellar/gh-address-cr/3.24.1/libexec")
        brew_source = detect_install_source(
            prefix=brew_prefix, executable=brew_prefix / "bin/python", direct_url_text=""
        )
        self.assertEqual(brew_source.kind, "homebrew")
        self.assertFalse(brew_source.managed_by_uv_tool)
        self.assertEqual(brew_source.display_command, "brew upgrade gh-address-cr")

        pipx_prefix = Path("/Users/example/.local/pipx/venvs/gh-address-cr")
        pipx_source = detect_install_source(
            prefix=pipx_prefix, executable=pipx_prefix / "bin/python", direct_url_text=""
        )
        self.assertEqual(pipx_source.kind, "pipx")
        self.assertFalse(pipx_source.managed_by_uv_tool)
        self.assertEqual(pipx_source.display_command, "pipx upgrade gh-address-cr")

        editable_source = detect_install_source(
            prefix=Path("/tmp/worktree/.venv"),
            executable=Path("/tmp/worktree/.venv/bin/python"),
            direct_url_text=json.dumps({"url": "file:///tmp/worktree", "dir_info": {"editable": True}}),
        )
        self.assertEqual(editable_source.kind, "editable")
        self.assertFalse(editable_source.managed_by_uv_tool)

        venv_source = detect_install_source(
            prefix=Path("/tmp/project/.venv"),
            executable=Path("/tmp/project/.venv/bin/python"),
            direct_url_text="",
        )
        self.assertEqual(venv_source.kind, "pip_venv")
        self.assertFalse(venv_source.managed_by_uv_tool)
        self.assertEqual(venv_source.display_command, "python3 -m pip install --upgrade gh-address-cr")

    def _run_update(self, argv: list[str], source: InstallSource | None = None):
        patches = []
        if source is not None:
            patches.append(patch("gh_address_cr.commands.update.detect_install_source", return_value=source))
        with contextlib.ExitStack() as stack:
            for ctx in patches:
                stack.enter_context(ctx)
            code, root, spans, stdout = run_cli_under_memory_exporter(argv, extra_env={"DISABLE_TELEMETRY": "1"})
        return code, stdout, root, spans

    def test_update_help_and_rejects_dev_flag(self):
        from gh_address_cr import cli

        code, stdout, _, _ = self._run_update(["update", "--help"])
        self.assertEqual(code, 0)
        self.assertIn("usage: gh-address-cr update", stdout)

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = cli.main(["update", "--dev"])
        self.assertEqual(code, 2)
        self.assertIn("Unsupported argument for update: --dev", stderr.getvalue())

    def test_update_check_emits_telemetry_without_running_upgrade(self):
        source = InstallSource(
            kind="uv_tool",
            managed_by_uv_tool=True,
            upgrade_command=("uv", "tool", "upgrade", "gh-address-cr"),
            display_command="uv tool upgrade gh-address-cr",
        )
        with patch("gh_address_cr.commands.update.run_cmd") as mock_run:
            code, stdout, _, spans = self._run_update(["update", "--check"], source=source)
        self.assertEqual(code, 0)
        mock_run.assert_not_called()
        payload = json.loads(stdout)
        self.assertEqual(payload["status"], "CHECK_ONLY")
        self.assertEqual(payload["install_source"], "uv_tool")
        self.assertEqual(payload["current_version"], __version__)
        root_spans = [span for span in spans if span.kind == SpanKind.INTERNAL]
        self.assertTrue(root_spans)
        events = [event for span in root_spans for event in span.events if event.name == "update.install_source_detected"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].attributes["gh_address_cr.install_source"], "uv_tool")

    def test_update_runs_uv_upgrade_and_reinstall_paths(self):
        uv_upgrade = InstallSource(
            kind="uv_tool",
            managed_by_uv_tool=True,
            upgrade_command=("uv", "tool", "upgrade", "gh-address-cr"),
            display_command="uv tool upgrade gh-address-cr",
        )
        with (
            patch("gh_address_cr.commands.update.shutil.which", return_value="/opt/homebrew/bin/uv"),
            patch(
                "gh_address_cr.commands.update.run_cmd",
                return_value=subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr=""),
            ) as mock_run,
        ):
            code, stdout, _, _ = self._run_update(["update"], source=uv_upgrade)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stdout)["status"], "UPDATED")
        mock_run.assert_called_once()
        self.assertEqual(mock_run.call_args.args[0], ["uv", "tool", "upgrade", "gh-address-cr"])

        uv_reinstall = InstallSource(
            kind="uv_tool",
            managed_by_uv_tool=True,
            upgrade_command=("uv", "tool", "install", "--force", "gh-address-cr"),
            display_command="uv tool install --force gh-address-cr",
        )
        with (
            patch("gh_address_cr.commands.update.shutil.which", return_value="/opt/homebrew/bin/uv"),
            patch(
                "gh_address_cr.commands.update.run_cmd",
                return_value=subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="network error"),
            ) as mock_run,
        ):
            code, stdout, _, _ = self._run_update(["update"], source=uv_reinstall)
        self.assertEqual(code, 1)
        payload = json.loads(stdout)
        self.assertEqual(payload["reason_code"], "UPDATE_COMMAND_FAILED")
        self.assertEqual(payload["stderr"], "network error")
        self.assertEqual(mock_run.call_args.args[0], ["uv", "tool", "install", "--force", "gh-address-cr"])

        with patch("gh_address_cr.commands.update.shutil.which", return_value=None):
            code, stdout, _, _ = self._run_update(["update"], source=uv_upgrade)
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(stdout)["reason_code"], "UV_NOT_FOUND")

    def test_update_external_package_managers_return_guidance_without_mutation(self):
        brew = InstallSource(
            kind="homebrew",
            managed_by_uv_tool=False,
            upgrade_command=(),
            display_command="brew upgrade gh-address-cr",
            hint="Installed via Homebrew. Run `brew upgrade gh-address-cr`, or switch to uv (`brew uninstall gh-address-cr && uv tool install gh-address-cr`).",
        )
        with patch("gh_address_cr.commands.update.run_cmd") as mock_run:
            code, stdout, _, _ = self._run_update(["update", "--human"], source=brew)
        self.assertEqual(code, 2)
        mock_run.assert_not_called()
        self.assertIn("brew upgrade gh-address-cr", stdout)
        self.assertIn("homebrew", stdout)

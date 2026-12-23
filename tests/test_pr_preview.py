"""PR wheel identity and reviewer delivery contracts."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from shutil import which
from unittest.mock import patch
from zipfile import ZipFile

import yaml
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode
from packaging.version import Version

from gh_address_cr.otel_tracing import release_channel
from scripts.release import pr_preview
from scripts.release.pr_preview import (
    add_dev_entrypoint,
    card,
    check_wheel,
    resolve_base_version,
    seal,
    skill_note,
    verify,
    version_for,
)

HEAD = "0123456" + "a" * 33
VERSION = "3.22.0a421.dev701"
IDENTITY = {"pr": "421", "head": HEAD, "runId": "7", "attempt": "1"}
WHEEL = f"gh_address_cr-{VERSION}-py3-none-any.whl"
RELEASE_URL = f"https://github.com/RbBtSn0w/gh-address-cr/releases/download/pr-preview/{WHEEL}"


class PreviewWheelTests(unittest.TestCase):
    def test_pep440_version_keeps_full_source_in_the_receipt(self):
        self.assertEqual(version_for("3.22.0rc1", "421", HEAD, "7", "1"), VERSION)
        self.assertEqual(version_for("2!3.22.0", "421", HEAD, "7", "1"), f"2!{VERSION}")
        self.assertNotIn("+", VERSION)
        self.assertTrue(Version(VERSION).is_devrelease)
        self.assertEqual(Version(VERSION).base_version, "3.22.0")
        self.assertEqual(release_channel(VERSION), "development")
        self.assertLess(Version(VERSION), Version(version_for("3.22.0", "421", HEAD, "7", "2")))
        with self.assertRaises(ValueError):
            version_for("3.22.0", "421", HEAD[:7], "7", "1")
        with self.assertRaises(ValueError):
            version_for("3.22.0", "0", HEAD, "7", "1")
        with self.assertRaises(ValueError):
            version_for("3.22.0", "421", HEAD, "0", "1")
        with self.assertRaises(ValueError):
            version_for("3.22.0", "421", HEAD, "7", "0")

    def test_resolve_base_version_advances_past_latest_stable_tag(self):
        tags = ["v3.24.1", "v3.25.0", "pr-preview", "v3.26.0rc1"]
        base = resolve_base_version("3.22.0", tags)
        self.assertEqual(base, "3.25.1")
        preview = version_for(base, "438", HEAD, "51125440938", "1")
        self.assertLess(Version("3.25.0"), Version(preview))
        self.assertLess(Version(preview), Version("3.25.1"))
        self.assertTrue(Version(preview).is_devrelease)
        self.assertEqual(resolve_base_version("4.0.0", ["v3.25.0"]), "4.0.0")
        self.assertEqual(resolve_base_version("3.22.0", []), "3.22.0")

    def test_add_dev_entrypoint_is_idempotent_and_strict(self):
        with tempfile.TemporaryDirectory() as temp:
            pyproject = Path(temp) / "pyproject.toml"
            pyproject.write_text(
                '[project.scripts]\ngh-address-cr = "gh_address_cr.__main__:main"\n',
                encoding="utf-8",
            )
            add_dev_entrypoint(pyproject)
            first = pyproject.read_text(encoding="utf-8")
            self.assertIn('gh-address-cr-dev = "gh_address_cr.__main__:main"\n', first)
            add_dev_entrypoint(pyproject)
            self.assertEqual(pyproject.read_text(encoding="utf-8"), first)
            pyproject.write_text('[project.scripts]\nother = "x:y"\n', encoding="utf-8")
            with self.assertRaises(ValueError):
                add_dev_entrypoint(pyproject)
            pyproject.write_text(
                '[project.scripts]\ngh-address-cr = "gh_address_cr.__main__:main"\n'
                'gh-address-cr-dev = "wrong:main"\n',
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                add_dev_entrypoint(pyproject)

    def test_check_installed_archive_receipt(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            wheel = directory / WHEEL

            def pack(name, version):
                with ZipFile(wheel, "w") as contents:
                    contents.writestr("gh_address_cr.dist-info/METADATA", f"Name: {name}\nVersion: {version}\n")

            pack("gh-address-cr", VERSION)
            receipt = seal(directory, VERSION, IDENTITY)
            self.assertEqual(verify(directory, IDENTITY), receipt)

            # Artifact-only fallback card (Step Summary / Fork PRs).
            panel = card(receipt, "RbBtSn0w/gh-address-cr", "123")
            self.assertIn(HEAD, panel)
            self.assertIn("123/zip", panel)
            self.assertIn("packaging attempt `1`", panel)
            self.assertIn(receipt["sha256"], panel)
            self.assertIn(f'"$preview_dir/{WHEEL}"', panel)
            self.assertNotIn('cd "$preview_dir"', panel)
            self.assertIn("if command -v sha256sum >/dev/null 2>&1; then sha256sum -c -; else shasum -a 256 -c -; fi", panel)
            self.assertEqual(panel.count("sha256sum -c -"), 1)
            with self.assertRaises(ValueError):
                skill_note("421; echo pwned")

            # Direct-URL PR comment card without skill changes.
            rel_panel = card(receipt, "RbBtSn0w/gh-address-cr", "123", download_url=RELEASE_URL)
            self.assertIn("### Install this PR (`uv`)", rel_panel)
            self.assertIn(f'uv tool install --force --python 3.12 "{RELEASE_URL}"', rel_panel)
            self.assertIn("gh-address-cr --version", rel_panel)
            self.assertIn("Switch back to stable: `uv tool install --force gh-address-cr`", rel_panel)
            self.assertIn("brew uninstall gh-address-cr", rel_panel)
            self.assertIn("### Try without installing", rel_panel)
            self.assertIn(f'uvx --python 3.12 --from "{RELEASE_URL}" \\', rel_panel)
            self.assertIn("gh-address-cr address RbBtSn0w/gh-address-cr 421 --lean", rel_panel)
            self.assertIn(f'pipx run --spec "{RELEASE_URL}" gh-address-cr --version', rel_panel)
            self.assertIn(f'"{RELEASE_URL}#sha256={receipt["sha256"]}"', rel_panel)
            self.assertNotIn("#sha256=", rel_panel.split("uvx --python 3.12 --from", 1)[1].splitlines()[0])
            self.assertIn("if command -v uvx >/dev/null 2>&1; then", rel_panel)
            self.assertIn('"$preview_dir/venv/bin/python" -m pip install', rel_panel)
            self.assertNotIn("Skill changes included", rel_panel)
            self.assertNotIn("<!-- pr-skill-note -->", rel_panel)

            # Direct-URL card with skill changes and marker mode.
            skill_panel = card(
                receipt, "RbBtSn0w/gh-address-cr", "123", download_url=RELEASE_URL, skill_changed=True
            )
            self.assertIn("Skill changes included", skill_panel)
            self.assertIn("gh pr checkout 421", skill_panel)
            marker_panel = card(
                receipt, "RbBtSn0w/gh-address-cr", "123", download_url=RELEASE_URL, include_skill_marker=True
            )
            self.assertIn("\n<!-- pr-skill-note -->\n", marker_panel)

            with self.assertRaisesRegex(ValueError, "expected source"):
                verify(directory, {**IDENTITY, "head": "b" * 40})
            with self.assertRaisesRegex(ValueError, "expected source"):
                verify(directory, {**IDENTITY, "attempt": "2"})
            with self.assertRaisesRegex(ValueError, "Wheel filename"):
                check_wheel(wheel, "3.22.0a420.dev701")
            pack("wrong-name", VERSION)
            with self.assertRaisesRegex(ValueError, "METADATA"):
                check_wheel(wheel, VERSION)
            pack("gh-address-cr", "3.22.0a420.dev701")
            with self.assertRaisesRegex(ValueError, "METADATA"):
                check_wheel(wheel, VERSION)
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                verify(directory, IDENTITY)

    def test_preview_helper_uses_release_span_lifecycle(self):
        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        with (
            patch.object(pr_preview.shared, "initialize_telemetry", return_value=provider.get_tracer("test")),
            patch.object(pr_preview.shared, "shutdown_telemetry"),
            patch("builtins.print"),
            patch("sys.argv", ["pr_preview.py", "version", "/private/preview-fixture"]),
            patch.dict(os.environ, {
                "PR_NUMBER": "421", "PR_HEAD": HEAD, "GITHUB_RUN_ID": "7", "GITHUB_RUN_ATTEMPT": "1",
            }),
        ):
            self.assertEqual(pr_preview.shared.traced_main(pr_preview.main), 0)
            with patch.dict(os.environ, {"PR_HEAD": "invalid"}), self.assertRaises(ValueError):
                pr_preview.shared.traced_main(pr_preview.main)
        success, failure = exporter.get_finished_spans()
        self.assertEqual(success.kind, SpanKind.INTERNAL)
        self.assertEqual(success.attributes["process.exit.code"], 0)
        self.assertEqual(success.attributes["process.pid"], os.getpid())
        self.assertTrue(success.attributes["process.executable.name"])
        self.assertEqual(success.events[0].attributes["release.phase"], "version")
        self.assertEqual(failure.status.status_code, StatusCode.ERROR)
        self.assertIn("error.type", failure.attributes)
        self.assertNotIn("/private/preview-fixture", str([success.attributes, failure.attributes]))
        provider.shutdown()

    @unittest.skipUnless(which("node"), "Node is required to exercise the actual Actions script")
    def test_wheel_workflow_requires_matching_successful_python_ci(self):
        workflow = yaml.safe_load(Path(".github/workflows/pr-preview.yml").read_text())
        verify_ci = workflow["jobs"]["verify-ci"]
        self.assertEqual(verify_ci["permissions"], {"actions": "read", "pull-requests": "read"})
        job = workflow["jobs"]["pr-preview"]
        self.assertEqual(job["needs"], "verify-ci")
        self.assertIn("needs.verify-ci.outputs.preview-needed == 'true'", job["if"])
        self.assertEqual(job["env"]["DISABLE_TELEMETRY"], "1")
        self.assertEqual(job["steps"][0]["with"]["ref"], "${{ github.event.pull_request.head.sha }}")
        self.assertTrue(job["steps"][0]["with"]["fetch-tags"])
        self.assertEqual(job["steps"][1]["with"]["ref"], "${{ github.workflow_sha }}")
        pack_run = job["steps"][4]["run"]
        self.assertIn('helper="$tools/scripts/release/pr_preview.py"', pack_run)
        self.assertIn('python "$helper" add-dev-entrypoint "$preview" --pyproject pyproject.toml', pack_run)
        self.assertIn('test "$(venv/bin/gh-address-cr-dev --version)" = "gh-address-cr $version"', pack_run)
        source = verify_ci["steps"][0]["with"]["script"]
        harness = r"""
const assert = require('node:assert/strict');
const source = require('node:fs').readFileSync(0, 'utf8');
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
const runScript = new AsyncFunction('github', 'context', 'core', 'setTimeout', source);
const head = { sha: 'a'.repeat(40), ref: 'feature/wheel', repo: { id: 2 } };
const created_at = '2026-11-25T05:00:00Z';
const matching = {
  id: 10, head_sha: head.sha, head_branch: head.ref, head_repository: { id: 2 },
  created_at, pull_requests: [], status: 'completed', conclusion: 'success',
};
let result = matching;
let polls = 0;
let changedFiles = [{ filename: 'src/gh_address_cr/cli.py' }];
let outputs = {};
const execute = () => {
  outputs = {};
  return runScript({
    rest: {
      actions: {
        getWorkflowRun: async () => ({ data: { created_at } }),
        listWorkflowRuns: async options => {
          assert.equal(options.workflow_id, 'ci.yml');
          assert.equal(options.event, 'pull_request');
          assert.equal(options.head_sha, head.sha);
          return { data: { workflow_runs: [
            { ...matching, id: 9, head_repository: { id: 3 } },
            { ...matching, id: 8, created_at: '2026-11-22T05:00:00Z' },
            ++polls === 1 ? { ...result, status: 'in_progress' } : result,
          ] } };
        },
      },
      pulls: {
        listFiles: async () => changedFiles,
      },
    },
    paginate: (fn, args) => fn(args),
  }, { repo: { owner: 'RbBtSn0w', repo: 'gh-address-cr' }, payload: {
    pull_request: { head, number: 421 },
  }, runId: 11 }, { setOutput: (key, value) => { outputs[key] = value; }, notice() {} }, callback => callback());
};

(async () => {
  await execute();
  assert.deepEqual(outputs, { 'preview-needed': 'true', 'run-id': 10 });
  assert.equal(polls, 2);
  result = { ...matching, conclusion: 'failure' };
  await assert.rejects(execute(), /Python CI failed/);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(
            ["node", "-e", harness], input=source, capture_output=True, text=True, timeout=15, check=False
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(which("node"), "Node is required to exercise the actual Actions script")
    def test_wheel_workflow_skips_docs_and_website_only_prs_without_skipping_code_renames(self):
        workflow = yaml.safe_load(Path(".github/workflows/pr-preview.yml").read_text())
        source = workflow["jobs"]["verify-ci"]["steps"][0]["with"]["script"]
        harness = r"""
const assert = require('node:assert/strict');
const source = require('node:fs').readFileSync(0, 'utf8');
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
const runScript = new AsyncFunction('github', 'context', 'core', 'setTimeout', source);
const head = { sha: 'a'.repeat(40), ref: 'docs/update', repo: { id: 2 } };
const created_at = '2026-11-25T05:00:00Z';
const matching = {
  id: 22, head_sha: head.sha, head_branch: head.ref, head_repository: { id: 2 },
  created_at, pull_requests: [], status: 'completed', conclusion: 'success',
};
let changedFiles = [];
let changedFilesCount = undefined;
let listWorkflowRunsCalls = 0;
let outputs = {};
let notices = [];
const execute = () => {
  outputs = {};
  notices = [];
  listWorkflowRunsCalls = 0;
  return runScript({
    rest: {
      actions: {
        getWorkflowRun: async () => ({ data: { created_at } }),
        listWorkflowRuns: async () => {
          listWorkflowRunsCalls += 1;
          return { data: { workflow_runs: [matching] } };
        },
      },
      pulls: {
        listFiles: async () => changedFiles,
      },
    },
    paginate: (fn, args) => fn(args),
  }, { repo: { owner: 'RbBtSn0w', repo: 'gh-address-cr' }, payload: {
    pull_request: { head, number: 421, changed_files: changedFilesCount },
  }, runId: 11 }, {
    setOutput: (key, value) => { outputs[key] = value; },
    notice: msg => { notices.push(msg); },
  }, callback => callback());
};

(async () => {
  // Pure docs/website/root-md/LICENSE/template/.vscode changes skip CI polling and preview wheel build.
  changedFiles = [
    { filename: 'docs/github-actions.md' },
    { filename: 'website/index.html' },
    { filename: 'README.md' },
    { filename: 'LICENSE' },
    { filename: '.vscode/settings.json' },
    { filename: '.github/ISSUE_TEMPLATE/ai-agent-feedback.md' },
    { filename: '.github/PULL_REQUEST_TEMPLATE/pull_request_template.md' },
  ];
  await execute();
  assert.deepEqual(outputs, { 'preview-needed': 'false' });
  assert.equal(listWorkflowRunsCalls, 0);
  assert.equal(notices.length, 1);

  // Renaming from source code into docs/ must NOT skip preview generation or CI wait.
  changedFiles = [{ filename: 'docs/x.md', previous_filename: 'src/x.py' }];
  await execute();
  assert.deepEqual(outputs, { 'preview-needed': 'true', 'run-id': 22 });
  assert.equal(listWorkflowRunsCalls, 1);

  // Incomplete file listing (exceeding API cap or reported changed_files) must NOT skip preview.
  changedFiles = [{ filename: 'docs/only-doc.md' }];
  changedFilesCount = 3001;
  await execute();
  assert.deepEqual(outputs, { 'preview-needed': 'true', 'run-id': 22 });
  assert.equal(listWorkflowRunsCalls, 1);

  changedFiles = Array.from({ length: 3000 }, (_, i) => ({ filename: `docs/f${i}.md` }));
  changedFilesCount = 3000;
  await execute();
  assert.deepEqual(outputs, { 'preview-needed': 'true', 'run-id': 22 });
  assert.equal(listWorkflowRunsCalls, 1);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(
            ["node", "-e", harness], input=source, capture_output=True, text=True, timeout=15, check=False
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(which("node"), "Node is required to exercise the actual Actions script")
    def test_comment_job_publishes_wheel_prunes_stale_and_toggles_skill_note(self):
        workflow_text = Path(".github/workflows/pr-preview.yml").read_text()
        self.assertEqual(
            workflow_text.count(f"const wheelPattern = /{pr_preview.PREVIEW_WHEEL_RE.pattern}/;"),
            2,
        )
        self.assertIn(f"const tag = '{pr_preview.RELEASE_TAG}';", workflow_text)
        workflow = yaml.safe_load(workflow_text)
        comment = workflow["jobs"]["pr-preview-comment"]
        self.assertEqual(
            comment["permissions"],
            {"actions": "read", "contents": "write", "pull-requests": "write"},
        )
        source = comment["steps"][2]["with"]["script"]
        with tempfile.TemporaryDirectory() as temp:
            runner_temp = Path(temp)
            preview_dir = runner_temp / "comment-preview"
            preview_dir.mkdir()
            wheel = preview_dir / WHEEL
            with ZipFile(wheel, "w") as contents:
                contents.writestr("gh_address_cr.dist-info/METADATA", f"Name: gh-address-cr\nVersion: {VERSION}\n")
            wheel_size = wheel.stat().st_size
            receipt = seal(preview_dir, VERSION, IDENTITY)
            (preview_dir / "release-card.md").write_text(
                card(receipt, "RbBtSn0w/gh-address-cr", "99999999999999", download_url=RELEASE_URL, include_skill_marker=True)
            )
            (preview_dir / "skill-note.md").write_text(skill_note("421") + "\n")
            harness = r"""
const assert = require('node:assert/strict');
const source = require('node:fs').readFileSync(0, 'utf8');
const runScript = new Function('github', 'context', 'core', 'require', 'process',
  'return (async () => {' + source + '\n})();');
const now = Date.now();
const fresh = new Date(now - 2 * 86400 * 1000).toISOString();
const expired = new Date(now - 15 * 86400 * 1000).toISOString();
const head = process.env.PR_HEAD;
const wheel = process.env.EXPECTED_WHEEL;
const wheelSize = Number(process.env.EXPECTED_WHEEL_SIZE);
const pr = {
  number: 421, state: 'open', head: { sha: head, repo: { id: 2 } }, base: { ref: 'main', repo: { id: 2 } },
};
const legacyTarball = { id: 1, name: 'gh-address-cr-pr385-aaaa-1-1.tar.gz', created_at: expired, browser_download_url: 'https://example/tar' };
const oldSamePr = { id: 2, name: 'gh_address_cr-3.22.0a421.dev601-py3-none-any.whl', created_at: fresh, browser_download_url: 'https://example/old' };
const expiredOtherPr = { id: 3, name: 'gh_address_cr-3.22.0a999.dev501-py3-none-any.whl', created_at: expired, browser_download_url: 'https://example/exp' };
const expiredOpenOtherPr = { id: 5, name: 'gh_address_cr-3.22.0a777.dev501-py3-none-any.whl', created_at: expired, browser_download_url: 'https://example/exp-open' };
const freshOtherPr = { id: 4, name: 'gh_address_cr-3.22.0a888.dev801-py3-none-any.whl', created_at: fresh, browser_download_url: 'https://example/fresh' };
let assets = [legacyTarball, oldSamePr, expiredOtherPr, expiredOpenOtherPr, freshOtherPr];
let deleted = [];
let uploaded = [];
let createdComments = [];
let updatedComments = [];
let changedFiles = [{ filename: 'docs/moved.md', previous_filename: 'skill/old.md' }];
let comments = [];
let releaseMissing = true;
let createRace = true;
let alterUploadUrl = false;
const release = { id: 55 };
const github = {
  rest: {
    repos: {
      getReleaseByTag: async () => {
        if (releaseMissing) { const e = new Error('not found'); e.status = 404; throw e; }
        return { data: release };
      },
      createRelease: async () => {
        releaseMissing = false;
        if (createRace) { createRace = false; const e = new Error('exists'); e.status = 422; throw e; }
        return { data: release };
      },
      listReleaseAssets: async () => assets,
      uploadReleaseAsset: async params => {
        uploaded.push(params.name);
        const url = alterUploadUrl
          ? 'https://github.com/RbBtSn0w/gh-address-cr/releases/download/pr-preview/altered.whl'
          : `https://github.com/RbBtSn0w/gh-address-cr/releases/download/pr-preview/${params.name}`;
        return { data: { id: 99, state: 'uploaded', name: params.name, browser_download_url: url } };
      },
      deleteReleaseAsset: async ({ asset_id }) => {
        deleted.push(asset_id);
        if (asset_id === 2) { const e = new Error('gone'); e.status = 404; throw e; }
      },
    },
    pulls: {
      get: async ({ pull_number }) => {
        if (pull_number === 999) return { data: { number: 999, state: 'closed' } };
        if (pull_number === 777) return { data: { number: 777, state: 'open' } };
        return { data: pr };
      },
      listFiles: async () => changedFiles,
    },
    issues: {
      listComments: async () => comments,
      createComment: async args => { createdComments.push(args.body); },
      updateComment: async args => { updatedComments.push(args.body); },
    },
  },
  paginate: (fn, args) => fn(args),
};
const execute = () => runScript(
  github,
  { repo: { owner: 'RbBtSn0w', repo: 'gh-address-cr' } },
  { notice() {} },
  require,
  process,
);
(async () => {
  await execute();
  assert.deepEqual(uploaded, [wheel]);
  assert.deepEqual(deleted.sort((a, b) => a - b), [2, 3]);
  assert.equal(createdComments.length, 1);
  assert.match(createdComments[0], /Skill changes included/);
  assert.doesNotMatch(createdComments[0], /<!-- pr-skill-note -->/);
  assert.doesNotMatch(createdComments[0], /99999999999999/);
  assert.match(createdComments[0], /artifacts\/123\/zip/);

  // Comment-only rerun with existing uploaded asset (exact size) and no skill/ changes skips upload.
  uploaded = [];
  deleted = [];
  changedFiles = [{ filename: 'src/gh_address_cr/cli.py' }];
  const goodAsset = {
    id: 99, state: 'uploaded', size: wheelSize, name: wheel, created_at: fresh,
    browser_download_url: `https://github.com/RbBtSn0w/gh-address-cr/releases/download/pr-preview/${wheel}`,
  };
  assets = [legacyTarball, freshOtherPr, goodAsset];
  comments = [{ id: 10, user: { login: 'github-actions[bot]' }, body: createdComments[0] }];
  await execute();
  assert.deepEqual(uploaded, []);
  assert.deepEqual(deleted, []);
  assert.equal(updatedComments.length, 1);
  assert.doesNotMatch(updatedComments[0], /Skill changes included/);
  assert.doesNotMatch(updatedComments[0], /<!-- pr-skill-note -->/);

  // Existing incomplete ('starter') asset is deleted and re-uploaded cleanly.
  uploaded = [];
  deleted = [];
  assets = [legacyTarball, freshOtherPr, { ...goodAsset, id: 77, state: 'starter', size: 0 }];
  await execute();
  assert.deepEqual(deleted, [77]);
  assert.deepEqual(uploaded, [wheel]);

  // Uploaded asset with mismatched size fails loudly.
  assets = [legacyTarball, freshOtherPr, { ...goodAsset, size: wheelSize + 1 }];
  await assert.rejects(execute(), /size/);

  // Altered upload URL fails loudly.
  assets = [];
  alterUploadUrl = true;
  await assert.rejects(execute(), /altered/);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
            env = {
                **os.environ,
                "RUNNER_TEMP": str(runner_temp),
                "PR_NUMBER": "421",
                "PR_HEAD": HEAD,
                "SOURCE_RUN_ID": "7",
                "PACKAGING_ATTEMPT": "1",
                "ARTIFACT_ID": "123",
                "EXPECTED_WHEEL": WHEEL,
                "EXPECTED_WHEEL_SIZE": str(wheel_size),
            }
            result = subprocess.run(
                ["node", "-e", harness], input=source, env=env, capture_output=True, text=True, timeout=15, check=False
            )
            self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(which("node"), "Node is required to exercise the actual Actions script")
    def test_cleanup_job_removes_only_closed_pr_wheels_and_retires_comment(self):
        workflow = yaml.safe_load(Path(".github/workflows/pr-preview.yml").read_text())
        cleanup = workflow["jobs"]["pr-preview-cleanup"]
        source = cleanup["steps"][0]["with"]["script"]
        harness = r"""
const assert = require('node:assert/strict');
const source = require('node:fs').readFileSync(0, 'utf8');
const runScript = new Function('github', 'context', 'core',
  'return (async () => {' + source + '\n})();');
let releaseMissing = false;
let livePr = { number: 421, state: 'closed', merged: true };
let deleted = [];
let updated = [];
let notices = [];
const assets = [
  { id: 1, name: 'gh-address-cr-pr421-aaaa-1-1.tar.gz' },
  { id: 2, name: 'gh_address_cr-3.22.0a421.dev701-py3-none-any.whl' },
  { id: 3, name: 'gh_address_cr-3.22.0a999.dev701-py3-none-any.whl' },
];
const comments = [
  { id: 11, user: { login: 'github-actions[bot]' }, body: '<!-- pr-installable-preview -->\nold body' },
];
const github = {
  rest: {
    pulls: {
      get: async () => ({ data: livePr }),
    },
    repos: {
      getReleaseByTag: async () => {
        if (releaseMissing) { const e = new Error('not found'); e.status = 404; throw e; }
        return { data: { id: 55 } };
      },
      listReleaseAssets: async () => assets,
      deleteReleaseAsset: async ({ asset_id }) => { deleted.push(asset_id); },
    },
    issues: {
      listComments: async () => comments,
      updateComment: async args => { updated.push(args.body); },
    },
  },
  paginate: (fn, args) => fn(args),
};
const core = { notice: message => { notices.push(message); } };
(async () => {
  // Reopened PR skips stale cleanup completely.
  livePr = { number: 421, state: 'open', merged: false };
  await runScript(github, { repo: { owner: 'RbBtSn0w', repo: 'gh-address-cr' }, payload: { pull_request: { number: 421, merged: false } } }, core);
  assert.deepEqual(deleted, []);
  assert.deepEqual(updated, []);
  assert.equal(notices.length, 1);

  livePr = { number: 421, state: 'closed', merged: true };
  await runScript(github, { repo: { owner: 'RbBtSn0w', repo: 'gh-address-cr' }, payload: { pull_request: { number: 421, merged: true } } }, core);
  assert.deepEqual(deleted, [2]);
  assert.equal(updated.length, 1);
  assert.match(updated[0], /PR Preview · Retired/);
  assert.match(updated[0], /was merged/);
  assert.match(updated[0], /uv tool install --force gh-address-cr/);

  // Missing release still retires comment without throwing.
  deleted = [];
  updated = [];
  releaseMissing = true;
  livePr = { number: 421, state: 'closed', merged: false };
  await runScript(github, { repo: { owner: 'RbBtSn0w', repo: 'gh-address-cr' }, payload: { pull_request: { number: 421, merged: false } } }, core);
  assert.deepEqual(deleted, []);
  assert.equal(updated.length, 1);
  assert.match(updated[0], /was closed/);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(
            ["node", "-e", harness], input=source, capture_output=True, text=True, timeout=15, check=False
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(which("node"), "Node is required to exercise the actual Actions script")
    def test_resolver_uses_successful_upload_after_comment_only_rerun(self):
        workflow = yaml.safe_load(Path(".github/workflows/pr-preview.yml").read_text())
        comment = workflow["jobs"]["pr-preview-comment"]
        source = comment["steps"][0]["with"]["script"]
        self.assertTrue(comment["steps"][1]["with"]["merge-multiple"])
        harness = r"""
const assert = require('node:assert/strict');
const source = require('node:fs').readFileSync(0, 'utf8');
const runScript = new Function('github', 'context', 'core', 'process',
  'return (async () => {' + source + '\n})();');
const head = 'a'.repeat(40);
const run = {
  id: 7, path: '.github/workflows/pr-preview.yml@refs/pull/421/merge', event: 'pull_request', run_attempt: 2,
  repository: { id: 2 }, head_repository: { id: 2 }, head_sha: head,
};
const pr = {
  number: 421, state: 'open', head: { sha: head, repo: { id: 2 } }, base: { ref: 'main', repo: { id: 2 } },
};
const artifact = { name: 'pr-preview-421-' + head + '-attempt-1', id: 123, expired: false };
let listed = [artifact];
let outputs = {};
const github = {
  rest: {
    actions: {
      getWorkflowRun: async () => ({ data: run }),
      listJobsForWorkflowRun: async () => [1, 2].map(run_attempt => ({
        name: 'PR preview package', run_id: 7, run_attempt, conclusion: 'success',
        steps: [{ name: 'Upload verified preview', conclusion: 'success' }],
      })),
      listWorkflowRunArtifacts: async () => listed,
    },
    pulls: { get: async () => ({ data: pr }) },
  },
  paginate: (fn, args) => fn(args),
};
const execute = () => runScript(github, {
  repo: { owner: 'RbBtSn0w', repo: 'gh-address-cr' },
  payload: { pull_request: { number: 421, head: { sha: head } } },
}, { setOutput: (key, value) => { outputs[key] = value; }, notice() {} }, { env: { SOURCE_RUN_ID: '7' } });
(async () => {
  await execute();
  assert.deepEqual(outputs, { pr: 421, head, attempt: 1, artifact: 123 });
  for (const unavailable of [[], [{ ...artifact, expired: true }]]) {
    listed = unavailable;
    await assert.rejects(execute(), /unexpired/);
  }
  outputs = {};
  pr.head.sha = 'b'.repeat(40);
  await execute();
  assert.deepEqual(outputs, {});
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(
            ["node", "-e", harness], input=source, capture_output=True, text=True, timeout=15, check=False
        )
        self.assertEqual(result.returncode, 0, result.stderr)

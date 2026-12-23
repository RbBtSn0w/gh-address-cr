# Community Marketplace distribution

The Community Marketplace branch `origin/marketplace` is **live** (published
from `v3.24.1`+ with `publication.json` schema `plugin-publication.v1`). The
OpenAI curated Plugin Directory is not a self-service publish target for this
repository, and macOS desktop UI installation and replacement remain pending
manual verification.

## Sources and installation

`skill/` owns the adapter content; `assets/plugin/` owns the unchanged PNG
bytes, which are copied without compression-library-dependent regeneration.
The repository-root
`.agents/plugins/marketplace.json` is a developer catalog whose local source is
`dist/plugin/gh-address-cr`. Build that payload before registering the catalog:

```bash
scripts/dev_setup.sh
source .venv/bin/activate
python3 scripts/build_plugin_payload.py --output dist/plugin/gh-address-cr
codex plugin marketplace add .agents/plugins/marketplace.json
codex plugin add gh-address-cr@gh-address-cr-community
```

Remote consumers use the live `marketplace` branch (`v3.24.1`+), which
includes the catalog and complete plugin payload:

```bash
codex plugin marketplace add RbBtSn0w/gh-address-cr --ref marketplace
codex plugin add gh-address-cr@gh-address-cr-community
```

Do not register the source branch `main` as a remote Marketplace: its ignored
build output is absent from Git. Choose either local or remote registration for
the catalog name `gh-address-cr-community`. Command syntax above was checked
against local Codex help; CI pins the official `@openai/codex@0.166.0` package
for an isolated, two-version Git installation test, and `origin/marketplace`
is live from `v3.24.1`+. This establishes CLI compatibility and remote branch
publication, not acceptance of the macOS desktop UI.

To fetch a newer catalog snapshot:

```bash
codex plugin marketplace upgrade gh-address-cr-community
```

Verify the active installation after refreshing:

```bash
codex plugin list --marketplace gh-address-cr-community --json
```

In the pinned Codex 0.166.0 CI test, explicit Marketplace upgrade advanced the
active installed version from 1.0.0 to 1.0.1. Repeating `codex plugin add gh-address-cr@gh-address-cr-community` also succeeded and preserved the new
version. Check the `installed` record and its enabled/version fields; available
catalog entries or a newer cached directory alone do not prove replacement.
This observation does not establish background updates, existing-session hot
reload, or the behavior of other client versions. Start a new session after
updating. There is no `codex plugin update` command in the tested CLI.

The plugin contains only the skill adapter; it neither bundles nor upgrades the
Python runtime. Install it with `pipx install gh-address-cr`, or update an
existing installation with `pipx upgrade gh-address-cr`.

## Release boundary

A stable source tag `vX.Y.Z` is the immutable publication identity. Read-only
`prepare --candidate <sha>` runs before that tag exists: HEAD must equal the
verified candidate, and tracked changes are allowed only in `pyproject.toml`
and `src/gh_address_cr/__init__.py` for final embedded version metadata.
Without `--candidate`, preparation requires HEAD to equal the existing tag.
Publication and recovery always verify the tag against the sealed source SHA;
they never execute a source generator or rebuild payloads. The helper prepares:

- `gh-address-cr-X.Y.Z.zip`, including hidden plugin metadata
- `gh-address-cr-X.Y.Z.zip.sha256`
- `publication.json`, schema `plugin-publication.v1`, recording source identity
  and build provenance

Actions transports the ZIP and receipts, rather than an unpacked payload that
could lose hidden files. After PyPI succeeds, the plugin publisher and Homebrew
publisher run as independent jobs. No-release runs do not publish the Marketplace. Plugin failure never repeats PyPI publication.

The writer uses the same repository's `GITHUB_TOKEN` with only `contents: write`;
no new PAT or cross-repository credential is needed. Normal publication checks
out the exact source SHA from the build. Recovery runs only when dispatched on the default branch and checks out that
trusted branch's implementation. Both writers share the fixed
`plugin-marketplace-publication` concurrency group with cancellation disabled.

GitHub Release assets are immutable recovery inputs. Identical existing asset
bytes are reusable; conflicting bytes fail rather than overwrite. Only after
assets are present does the helper project them onto the `marketplace` branch.
The branch is generated distribution output; do not edit it as another source
of truth. Publication uses a normal Git ref update, never a force push, and
reports success only after fetching and comparing the complete remote tree.

| Observed remote snapshot | Candidate action |
| --- | --- |
| Branch absent | Create the first snapshot |
| Candidate version newer | Advance the branch |
| Same version and identical snapshot | No-op |
| Same version with divergent content | Fail; investigate source/assets |
| Candidate version older | Report superseded; preserve newer snapshot |
| Malformed remote truth | Fail; investigate before repair |

Non-fast-forward races trigger a bounded reread/retry, not forced replacement.
Publication receipts and telemetry describe distribution; they never determine
PR-session state or `final-gate` truth. Telemetry errors remain visible and
fail-open; unsafe assets, source divergence, and unverified Git writes fail loud.

## Recovery

Use **Recover Plugin Marketplace** (`.github/workflows/plugin-marketplace.yml`)
with a stable version that already contains the plugin assets. The existing
3.22.0 release predates this lane and cannot be recovered through it. It accepts only a version
and reuses validated assets from that GitHub Release. It does not run
semantic-release, build a Python package, rebuild historical plugin assets, or
repeat PyPI upload. Missing assets are a hard stop; inspect the original release
run rather than rebuilding historical bytes in recovery.

The equivalent helper invocation from a trusted checkout is:

```bash
python -m scripts.release.plugin_release recover \
  --directory dist/plugin-release --version X.Y.Z
```

Source validation temporarily reproduces the tagged builder output and compares
it byte-for-byte with the existing ZIP, including generated manifests and images.
Those verification files are never uploaded or used to replace missing assets.

Normal and recovery publication obey the same version policy and remote
readback. An older recovery may legitimately finish as superseded.

## Rollout evidence and desktop UI status

Remote `origin/marketplace` publication (`v3.24.1`+) is live with verified
ZIP/checksum/receipt assets, PyPI prerequisite, and exact remote `marketplace`
tree readback. Install from the live GitHub `marketplace` branch and verify the
expected plugin version and skill content when validating a client environment.
macOS desktop UI installation and replacement remain an explicit open
acceptance gate; Linux CLI smoke and remote branch publication alone do not
close desktop UI verification.

## Bundle contract

`publication.json` has exactly these v1 fields: `schema_version`, `version`,
`source_tag`, `source_commit`, `archive`, `files`, `snapshot`, and `build_run_url`.
`archive` records the versioned ZIP name and SHA-256. `files` maps plugin-root
relative file paths to SHA-256 values. `snapshot` carries the catalog, fixed v1
README, and tagged LICENSE needed to restore the distribution tree. The build
URL is a public workflow-run link; local paths, credentials and telemetry are
not part of the receipt. The receipt excludes its own hash to avoid a
self-referential artifact boundary. A future receipt shape or README contract
change requires an explicit schema version and corresponding recovery tests.

The builder preserves `--output` and `--check`; `--archive PATH` creates the
same ZIP used by publication and optional manual account upload. `--check`
rejects an archive output request rather than creating files during validation.
Building requires the development tooling dependency PyYAML; it is not added
to the installed review runtime's dependencies.

## Antigravity plugin & Marketplace

The Codex payload under `dist/plugin/gh-address-cr` and the `origin/marketplace`
branch remain Codex-specific and unchanged. To build a separate Antigravity
plugin bundle without altering the Codex contract:

```bash
scripts/dev_setup.sh
source .venv/bin/activate
python3 -m scripts.build_antigravity_plugin --output dist/antigravity-plugin/gh-address-cr
```

Validate and install the generated bundle locally with the Antigravity CLI:

```bash
agy plugin validate --strict dist/antigravity-plugin/gh-address-cr
agy plugin install dist/antigravity-plugin/gh-address-cr
```

The bundle contains only Antigravity-supported top-level fields in
`plugin.json`, a bundled 512×512 `assets/logo.png`, a user-facing `README.md`,
the repository `LICENSE`, and the `skills/gh-address-cr/` payload copied from
`skill/`. It does not bundle the Python runtime CLI; install or upgrade it
separately with `pipx`.

Automated publication runs through `.github/workflows/antigravity-marketplace.yml`,
invoked by `.github/workflows/release.yml` via `workflow_call` after the stable
tag is created (or manually via `workflow_dispatch` with a required stable
`vX.Y.Z` tag). It is gated by `vars.RELEASE_ENABLED == 'true'`, runs the
builder and publisher from the trusted `github.workflow_sha` checkout while
reading `skill/`, `assets/plugin/`, and `LICENSE` from the selected stable tag
checked out under `source/` (so earlier stable tags such as `v3.25.0` can also
be backfilled when the marketplace branch does not already hold a newer version;
an older tag with a newer branch snapshot exits successfully with
`"published": false` and publishes nothing), verifies that the source commit is
tagged with `vX.Y.Z`, passes
`--version` explicitly to `scripts/build_antigravity_plugin.py`, and publishes
idempotently to the `antigravity-marketplace` branch using
`scripts/release/antigravity_plugin_release.py --expected-version` without
force-pushing. After pushing, it reads back the remote branch to verify exact
file contents.

To submit the validated plugin to the public Antigravity Marketplace
(`antigravity-plugins-partners`), use the official partner intake form:
https://forms.gle/2EX5RFYPoJe1UgxR9 (see
https://antigravity.google/docs/build-plugins for current checklist details).

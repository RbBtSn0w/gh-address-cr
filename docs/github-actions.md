# GitHub Actions navigation

| Workflow | Trigger and responsibility |
| --- | --- |
| Checks / Python | Path-aware tiered CI on PRs (`opened`, `synchronize`, `reopened`, `labeled`), `main` pushes, and weekly schedules. Metadata `pull_request_target` (`edited`) runs only `validate-base`; `changes` routes `docs-contracts`, `lint`, `test` (Python `3.13` by default on PRs, or `3.12`–`3.14` on `main`, weekly schedule, `pyproject.toml` changes, or `full-matrix`-labeled PRs), `package-and-plugin`, `otel-minimum-versions` (PR-scoped or full on `full_matrix`), `plugin-marketplace-smoke`, and `release-contracts` behind a single `ci-gate` (`if: always()`). |
| PR wheel preview | Same-repo and fork `pull_request` events targeting `main`. `verify-ci` skips waiting on Python CI and skips preview wheel builds for docs/website-only PRs; otherwise waits for matching `ci.yml` success before `pr-preview` builds/verifies the PEP 440 wheel and `pr-preview-comment` publishes/cleans the `pr-preview` sticky card. If a PR previously received a preview comment and is later force-pushed to docs/website-only, `verify-ci` skips preview generation without altering the earlier comment until the PR closes or updates with code changes. |
| PR Commit Semantics | PR title/body edits and source updates. Lints intended squash metadata without checking out PR code. |
| Release | Friday 07:00 UTC and manual main dispatch. Repeats candidate checks, analyzes/builds read-only, hands immutable bytes to dependent publishers. Disabled unless `RELEASE_ENABLED == true`. |
| Homebrew | Explicit reusable call or manual same-version recovery with `version`, `source_sha`, `rebuild`. Retains four platform build/install verification before stable tap update. |
| Recover Plugin Marketplace | Manual version-only recovery of existing verified release assets. Shares the marketplace publication lock. |

Task PRs target main. No promotion or sync-back workflows remain; `ci-gate` is the single required status check for `Checks / Python`.
Existing remote workflow registrations and historical run evidence may remain;
remote cleanup and external timer shutdown require separate authorization.

Use `gh workflow run release.yml --ref main` for an immediate release after a
validated merge. This uses exactly the scheduled checks and does not select a
version or bypass the activation gate. See [Main release train](release/main-train.md)
for source/artifact boundaries, strict history lint, activation and partial recovery.

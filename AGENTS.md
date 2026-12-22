# AGENTS.md

> This file owns architecture governance and day-to-day agent execution rules.
> Static design references live in `docs/rfcs/`; they do not select active work.

## Repository Model

This repository has two different scopes. Do not blur them:

- **Repository root**: Development, verification, CI, release metadata, and contributor guidance.
- **`skill/`**: The installable and published skill folder.

The released skill payload is the entire `skill/` directory. Files such as `tests/`, `.github/`, `pyproject.toml`, `README.md`, and this `AGENTS.md` support development and release, but are not part of the installed skill.

The payload directory name is `skill/`, but the product/runtime identity remains
`gh-address-cr`: the Python package, console entrypoint, repository URL,
`SKILL.md` frontmatter `name`, and `/gh-address-cr` invocation must not be
renamed to `skill`. Skills installer examples should select the payload folder
with `--skill skill`.

## Telemetry

- **OpenTelemetry (OTel)**: For every new feature or requirement added, ensure you implement corresponding OpenTelemetry instrumentation (spans, events, or metrics) to maintain observability.
- **OTel CLI Compliance**: All CLI programs and external subprocess wrappers must strictly follow the official [Semantic conventions for CLI programs](https://opentelemetry.io/docs/specs/semconv/cli/cli-spans/):
  - Use `SpanKind.INTERNAL` for the CLI's own execution (callee spans) and `SpanKind.CLIENT` for subprocess calls (caller spans).
  - Span names must default to `{process.executable.name}` (e.g. `"git"`, `"claude"`) or documented low-cardinality values.
  - Correctly record all **Required** attributes: `process.executable.name`, `process.exit.code`, and `process.pid`.
  - Correctly record `error.type` on failure spans (when `process.exit.code !== 0`) as **Conditionally Required**.
- **Telemetry Privacy**: **All telemetry data must comply with privacy standards**—never log raw file paths, personally identifiable information (PII), or user secrets/tokens. Sanitization is mandatory before collecting `process.command_args`: CLI argv goes through `sanitize_cli_argv`, which keeps only the executable basename and the recognized command token and redacts every other argument. Subprocess argv goes through `command_label`, which keeps the executable basename, a `python -m <module>` prefix when one is present, and at most one safe positional token, dropping every other flag and flag value; or through `subprocess_operation`, which reduces the command to a bounded category name and retains no argument at all.

## Scope and Authority

Follow this order of precedence:
1. Direct system, developer, and user instructions.
2. This `AGENTS.md` (Architecture, Governance & Execution).
3. Executable repository contracts in `tests/`.
4. Static design references in `docs/rfcs/` (historical context only).

## Infrastructure Guidelines

### Compatibility Policy
- Preserve or explicitly version public CLI, machine-readable, and packaged-skill contracts when changing behavior.
- Remove deprecated or legacy compatibility paths only when the replacement contract is documented, tested, and versioned as public behavior, or when direct instructions explicitly require removal.
- Prefer a clean current contract over hidden shims, aliases, or fallback branches kept only for historical behavior.

### CLI and Skill Evolution Policy
- Treat this CLI as local-first tooling while keeping public CLI and machine-readable contracts stable or explicitly versioned.
- Treat the published `skill/` payload with the same standard: current guidance may evolve, but public agent-facing behavior must remain documented and tested.
- Do not spend maintenance effort on hidden historical compatibility unless a preserved or versioned public contract requires it.
- When CLI or skill behavior is modernized, update obsolete flags, pathways, references, and compatibility glue in the same documented contract change.

### Python Environment
- **Version**: Python 3.12+ (enforced by `pyproject.toml`). Support covers the latest three stable CPython releases (3.12, 3.13, 3.14); drop the oldest when a new stable release ships or it reaches end of life.
- **Install for dev**: `scripts/dev_setup.sh`, then `source .venv/bin/activate` (required; test discovery depends on the installed package). Do not run `pip install -e .` against a system or Homebrew Python: it writes `gh-address-cr` into that Python's bin directory, shadows the released CLI, and makes `brew link` fail.

### Testable Contracts And Fail-Fast Changes
Public behavior changes MUST update code, docs, and executable tests together. The project MUST fail fast on missing tools, malformed producer output, invalid handoff formats, unsafe resolve-only handling, and unsupported public command usage. Silent fallbacks, hidden compatibility shims, alternate prompt contracts, and narrative-only findings ingestion are forbidden unless they are explicitly documented, tested, and versioned as public behavior.

### Verification Commands
Before claiming work is complete, run these local checks:
- **Install**: `scripts/dev_setup.sh` and activate `.venv` (required before running tests).
- **Linting**: `ruff check src tests scripts/build_plugin_payload.py` (configured in `pyproject.toml`).
- **Type Checking**: `python3 scripts/check_mypy_ratchet.py` (CI blocking gate; baseline 0 errors, config in `pyproject.toml`). Run it with the same interpreter that has the package installed so third-party stubs resolve.
- **Unit Tests**: `python3 -m unittest discover -s tests`.
- **CLI Smoke Test**: `python3 -m gh_address_cr --help`.
- **Agent Contract Smoke Test**: `python3 -m gh_address_cr agent manifest`.
- **Plugin Payload Checks**: `python3 scripts/build_plugin_payload.py --output dist/plugin/gh-address-cr` and `python3 scripts/build_plugin_payload.py --check`.

### Git Workflow
- **Status Check**: Always run `git status` before starting work.
- **Commit Format**: Use Conventional Commits (e.g., `feat:`, `fix:`, `docs:`, `refactor:`).
- **History**: Propose a draft commit message. Do not stage/commit unless explicitly requested.
- **PR Body Footer Hygiene**: When `PR Commit Semantics` is active, avoid inline `#<number>` tokens inside bullet lists (`@commitlint/lint` parses them as footer starts and fails `footer-leading-blank`); keep `Refs #N` / `Closes #N` in a trailing blank-line-separated paragraph.
- **Stale Merge-Ref CI Recovery**: If `branch_validation.py` fails with `ValueError: tested commit is not the event base/head merge` after `main` advances, run `gh pr update-branch <pr>` rather than rerunning the stale workflow.

## Path Conventions

- **In repo-root docs/tests**: Use repo-root paths like `src/gh_address_cr/cli.py`.
- **In skill-owned docs (`skill/`)**: Use skill-root-relative paths like `references/...` and `agents/openai.yaml`.
- **Do not rename product identifiers**: Use `gh-address-cr` for the runtime CLI, PyPI package, GitHub repository, skill name, and slash command.

## Execution Discipline

- **Read first**: Read relevant contracts in `README.md`, this file, and relevant executable contracts before editing.
- **Verify first**: Confirm current behavior or reproduce bugs before proposing fixes.
- **Fail fast**: Do not add silent fallbacks or hidden behavior changes.
- **Smallest change**: Default to the smallest safe change. Avoid opportunistic refactors.
- **Contract discipline**: If a public or agent-facing contract changes, update docs and tests together.
- **Skill/runtime feedback**: When the `gh-address-cr` workflow itself blocks progress because of a repeatable skill/runtime gap, use `python3 -m gh_address_cr submit-feedback ...` against this repository instead of burying the problem in PR findings or local notes.

### Architecture Preflight Gate

Before editing implementation code, complete an Architecture Preflight when a
change crosses a **blast-radius trigger**: it expands runtime state space,
introduces or reshapes telemetry ingestion/reporting contracts, changes
`final-gate` truth semantics, alters lease/orchestration ownership, adds new
artifact-backed decision surfaces, widens GitHub side effects, changes session
persistence semantics, changes Status-to-Action Map behavior, or introduces a
new structured agent protocol surface. Small local fixes that stay within the
existing protected baseline do not require the full preflight. When the trigger
fires, the preflight must identify:

- authoritative state owner
- external facts or event inputs
- projection or derived-state shape
- policy table, status-to-action map, or deterministic decision function
- side-effect command plan or outbox boundary
- artifact truth boundary and telemetry/reporting self-reference risks
- recovery, replay, and executable contract tests

If review or implementation feedback repeatedly adds edge branches in the same
design axis without reducing the state space, stop expanding conditionals and
create or update an architecture spec instead. Local bug fixes are acceptable
only when they reduce ambiguity or remove a branch; they must not introduce
unmodeled state flags, hidden fallback paths, artifact-backed truth, or new
layers that exceed the protected baseline without a recorded blast-radius
justification.

## Automated Agent PR Policy

Standing rulings for third-party bot PRs (e.g., `build_cr_summary`, `sanitize_cli_argv`, formatting, and agent journal files) live in `docs/automated-pr-policy.md`. Read it before opening or reviewing automated performance/security PRs.

## Completion Standard

A task is complete only when:
- The requested change is implemented and verified.
- The relevant contract docs remain consistent.
- `final-gate` passes (for PR-session handling work).
- PR-session completion evidence includes the readable `final-gate` metrics summary
  (`completion_summary.markdown`, or the rendered Markdown within
  `PR Completion Summary Guidance`) with telemetry coverage and report
  artifacts. Telemetry failures are fail-open for review completion, but
  telemetry diagnostics must remain visible.
- No unresolved high-severity issues were introduced.

## Architecture Rules

### I. Control Plane Owns Runtime State

`gh-address-cr` is a PR-scoped control plane owned by deterministic code: runtime state, intake routing, GitHub side effects, reply evidence, session metrics, loop safety, final gating, and telemetry ledgers/coverage/diagnostics MUST NOT be delegated to Markdown files or agent hints. Each PR session MUST have exactly one versioned authoritative runtime store (`runtime.sqlite3` is the current authoritative store; `session.json` and evidence/report files are derived read-only projections). Migrations MUST atomically designate the replacement, preserve recovery/replay, fail loudly on divergence, and forbid dual-primary operation. Materialized orchestration state (leases, queues) stays subordinate to runtime truth and is reconciled before every major action.


### II. CLI Is The Stable Public Interface

High-level CLI commands are the only agent-safe public surface. The interaction
between the agent and the control plane MUST follow the **Structured Agent Protocol**,
using formal `ActionRequest` and `ActionResponse` schemas. The control plane MUST
provide a stable **Status-to-Action Map** that derives safe next actions or stop
conditions from machine-readable summaries. The main public entrypoint is `review`;
advanced entrypoints such as `threads`, `findings`, `adapter`,
`review-to-findings`, `telemetry ingest`, and `telemetry summary` MAY exist for
explicit integrations but MUST NOT replace `review` as the default orchestration
path. Machine-readable outputs, reason codes, wait states, exit codes, cache
artifacts, and stable input contracts MUST be preserved or versioned when changed.


### III. Evidence-First Review Handling

Every review item MUST be verified before code changes are made. Each item MUST
be classified as `fix`, `clarify`, `defer`, or `reject`; out-of-scope work MUST
be deferred with rationale instead of silently stretching the current PR. GitHub
review threads require both reply and resolve. Terminal GitHub threads require
durable reply evidence from the current authenticated GitHub login, including a
concrete reply URL. Local findings require an explicit terminal handling note.
Completion MUST NOT be claimed until `final-gate` passes for the current PR
session.


### IV. Packaged Skill Boundary Is Explicit

Keep the repository root and packaged `skill/` payload separated (see `## Repository Model` and `## Path Conventions`). The **Deterministic Runtime** stays physically separated from the packaged skill adapter. The skill adapter is a **Thin Layer** (router and **Behavioral Policy Layer**) explaining safe runtime usage without authoritative business logic, state-machine transitions, or direct side effects.


### V. Testable Contracts

Public behavior changes MUST update code, docs, and executable tests together.
Silent fallbacks, hidden compatibility shims, alternate prompt contracts,
and narrative-only findings ingestion are forbidden unless they are explicitly
documented, tested, and versioned as public behavior.
Telemetry safety, source attribution, event fingerprinting, duplicate handling,
coverage labels, fail-open/fail-loud behavior, and final-gate/audit evidence
MUST be covered by executable contract or acceptance tests when changed.


### VI. Multi-Agent Coordination and Claim Leases

When a feature or workflow introduces genuine **multi-agent blast radius**, the
control plane MUST coordinate that work through explicit, item-scoped claim
leases. No agent or process MAY mutate a work item without an active lease. For
that blast-radius class, the system MUST define specialized roles
(coordinator, producer, triage, fixer, verifier, publisher, gatekeeper) and
enforce lease policies (expiry, reclaiming, conflict detection) to ensure
parallel execution is safe and auditable. Single-agent workflows are the
default supported path and MUST NOT be forced to carry orchestration weight
that they do not need.
**The coordination layer (Orchestrator) MUST follow a strict Delegation Pattern:
it manages the fleet and lease lifecycle, but MUST delegate all state transitions
and finding-specific logic to the authoritative Runtime Workflow.**


### VII. External Intake Is Replaceable

`gh-address-cr` productizes **PR Review Resolution**, not review production.
The project MUST remain agnostic of the specific review engine, prompt, or agent
vendor that generates findings. Review intake MUST be governed by the **Normalized
Findings Contract**. The control plane MUST NOT be coupled to a specific review
producer's internal implementation.


### VIII. Telemetry Is Attributed Observed Evidence

Workflow telemetry is observed evidence only: it MUST NOT resolve review items, mutate findings, or replace Principle III evidence. Preserve source attribution and emit explicit coverage labels (`complete`, `partial`, `runtime-only`, or `unavailable`). Keep OpenTelemetry tracing attached to live business functionality (not empty-shell wrappers).

External telemetry ingestion MUST use a vendor-neutral event contract that normalizes events, computes deterministic `event_fingerprint` values, deduplicates overlaps, and reports accepted/duplicate/rejected/diagnostic outcomes without inflating metrics. Telemetry artifacts MUST be public-safe (sanitize/reject tokens, credentials, raw prompts, usernames, machine IDs, and unnecessary absolute paths). Telemetry-specific commands fail loudly on malformed/unsafe/ambiguous input; core review-resolution flows (`review`, `address`, publish, reply, resolve, `final-gate`) remain fail-open and surface degraded coverage labels.

Layered span model (default): (1) one root invocation span per CLI run; (2) promote a step to a child span ONLY if it owns independent duration AND independent count, error boundary, or operational value (approved candidates: `gh_address_cr.adapter`, `gh_address_cr.command_session.operation`); (3) checkpoints (`preflight`, `session`, `ingest`, `gate`, summaries) stay span events. Cross-invocation sessions stay correlation-first (no synthetic cross-process parent-child links). Deviations require explicit rationale, verification evidence, and reviewer-visible approval criteria.


### IX. First-Principles Runtime Kernel

Review surfaces introducing new runtime-state blast radius MUST follow a first-principles kernel: external facts enter as typed events/inputs, current state derives via projections, policies are explicit tables/status-to-action maps/deterministic functions, and side effects execute as command/outbox entries recorded before becoming completion evidence.

Artifacts are evidence/reporting outputs, not authoritative truth unless modeled as a versioned event source with contract tests. Avoid self-referential completion semantics in telemetry/reporting by defining the excluded reporting boundary or using a non-self-referential artifact. `final-gate` remains a protected kernel surface following fact -> projection -> policy reasoning.

Features crossing the blast-radius triggers above MUST complete the checklist in `### Architecture Preflight Gate` before implementation; stop expanding conditionals and update an architecture spec if feedback keeps adding edge branches on the same axis.


### X. Minimal Viable Baseline and Complexity Budget

The protected baseline for this product is the irreducible review-resolution
journey plus OpenTelemetry of that live journey: findings -> classify -> reply + resolve
-> `final-gate`, with deterministic runtime ownership and preserved CLI contracts.
That baseline is the architectural floor.

Any new subsystem, framework, orchestration layer, telemetry plane, migration
meta-layer, or parallel state engine beyond that baseline MUST carry an
explicitly recorded blast-radius justification and explain why the simpler
baseline-preserving alternative was rejected. Complexity added only to manage
another non-retired layer is presumed invalid unless the justification proves
that it reduces long-term state space.


## Runtime Architecture

- **Runtime kernel** (when blast radius requires): typed facts/events, projections, policy engine, Status-to-Action Map, command planner, outbox executor, execution evidence, and replay/contract tests.
- **Core engine**: deterministic state machine, GitHub IO, findings normalization, session persistence, loop safety, final gate, audit artifacts, and baseline telemetry (leases and telemetry import ledgers remain optional layers).
- **CLI & Agent protocol**: stable public interface with structured `ActionRequest`/`ActionResponse` schemas (`fix`, `clarify`, `defer`, `reject`).
- **Skill**: thin Behavioral Policy Layer routing agent calls to CLI statuses.
- **External producers & telemetry**: replaceable normalized findings sources and observed telemetry feeds (never review-resolution decisions).

The CLI control plane owns session transitions, GitHub writes, reply/resolve ordering, and final-gate evaluation. Telemetry enriches reports but never alters item state or completion truth.

```text
external facts -> events -> projections -> policy -> command plan/outbox
-> execution evidence -> events -> final-gate proof
```

## Autonomous Development

Read the smallest governing contract, inspect the current implementation, implement
the requested change, and verify it with reproducible evidence. Plan dynamically;
no generated spec, plan, task checklist, slash command, or workflow manifest is
required. Public behavior changes update code, docs, and executable tests together.
Changes crossing an Architecture Preflight trigger record only the necessary
design decisions in `docs/rfcs/` before implementation. Small local fixes do not
require a design document.

### Risk-Matched Verification

Code changes MUST run the smallest verification that matches the scope. Public
CLI or packaging changes MUST include CLI smoke tests. Session, loop, reply,
resolve, or final-gate changes MUST include behavior tests. Documentation-only
changes MUST check repo-root versus skill-root paths and public contract consistency.

Telemetry changes crossing the telemetry blast-radius threshold MUST include
tests for safety filtering, deterministic fingerprints, duplicate or overlapping
imports, coverage labels, report artifacts, final-gate/audit integration, and
the fail-loud telemetry-command versus fail-open core-workflow boundary.

Runtime-kernel changes crossing the kernel blast-radius threshold MUST include
replay or contract tests proving that event inputs, projections, policy decisions,
side-effect plans, artifact boundaries, and final-gate outcomes agree.

Static RFCs are reference material, not active-task pointers or runtime truth.
Their historical status and implementation claims must be checked against current
code and tests. New work follows the user's request and current contracts.
Governance changes explain the reason, affected constraints, and verification in
the change description; template synchronization and constitution version bumps
are not required. Preserve the protected baseline and justify additional layers.

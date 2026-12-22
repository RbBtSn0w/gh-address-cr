# Gray-zone triage manifest, handling postures, and production disposition calibration

## Context

`docs/rfcs/053-explicit-resolve-disposition.md` (Issue #430) closed the runtime
`agent resolve` bypass by removing the implicit `--disposition fix` default,
requiring a non-empty `--why` rationale on every non-`--input` resolve call,
de-biasing `primary_action` (`command: null` with symmetric `options` for
unclassified unresolved GitHub threads in
`src/gh_address_cr/core/primary_action.py`), projecting read-only
`disposition_counts` in `src/gh_address_cr/core/runtime_kernel/final_gate.py`,
and emitting low-cardinality OTel span events in
`src/gh_address_cr/core/otel_semconv.py`.

Together with the three-way burden-of-proof guardrails in
`skill/references/cr-triage-checklist.md`, the design targets a complete
**three-way anti-drift loop** across all three failure modes:

- **Over-fix drift** (Layer 1 CLI hard constraints): rubber-stamping
  `--disposition fix` on scope creep, unrequested refactors, or external
  contract/trade-off changes.
- **Over-rejection drift** (Now checklist guardrail): dismissing valid,
  low-risk optional improvements as `reject` without codebase counter-evidence
  simply to avoid edits or pauses.
- **Over-deferral / avoidance drift** (three-layer defense in this RFC — rules,
  interaction, and Later calibration): parking confirmed, locally fixable
  in-scope defects in `defer` or a Triage Manifest "just to be safe" to avoid
  doing the fix work.

Two workflow ergonomics questions remain for the **Next** phase, plus one
post-release observability loop for **Later**:

1. **Gray-zone interruption cost and decision quality (Next Item 1)**: Pausing
   one thread at a time on PRs with several optional improvements or trade-off
   discussions creates repetitive back-and-forth and pushes agents back toward
   unilateral guesses; conversely, under-specified prompts force maintainers to
   re-read code and diffs before replying.
2. **Explicit opt-in for low-risk polish (Next Item 2)**: Maintainers sometimes
   want an agent to apply low-risk optional improvements automatically in a
   session while keeping hard red lines (counter-evidence for `reject`; human
   approval for external contract/default/trade-off changes) strictly locked.
3. **Empirical drift detection (Later Item)**: After release, maintainers need
   a privacy-safe way to measure whether the #430 runtime changes and
   `skill/` guidance drift toward over-fix, over-rejection, or over-deferral in
   production.

This RFC specifies Next Items 1 and 2 strictly within the packaged skill
behavioral policy layer (`skill/SKILL.md` and
`skill/references/cr-triage-checklist.md`) — with **zero new CLI flags**,
**zero runtime state-space expansion**, and **zero changes to the 4-state
terminal disposition contract** (`fix`, `clarify`, `defer`, `reject`) — and
defines the Later calibration loop on top of the existing OTel events and
`disposition_counts` projections.

---

## Reviewer-Agnostic Triage Taxonomy (Behavioral Policy Layer)

All Next policies classify review items purely from codebase facts and
change-impact / authority boundaries — never from reviewer identity, tone, or
vendor-specific severity/value/nit labels.

| Class | Codebase & Impact Definition | Runtime Mapping |
| --- | --- | --- |
| **Class A** — Verified in-scope defect | Reproducible correctness, state-consistency, concurrency, runtime, compatibility, packaging, or CI defect within the PR's scope and not crossing an external-contract or trade-off boundary. | Autonomous `fix` (or `trivial` fast-path for eligible doc/typo single threads). **Never** `defer` or park in the Triage Manifest "just to be safe". |
| **Class B** — Low-risk optional improvement | Valid, non-contract-breaking improvement (readability, ergonomics, non-behavioral cleanup, small local polish) that is not a strict defect and does not alter external contracts/defaults or force a trade-off. | Gray zone: **never** `reject`; handled via Decision-Ready Triage Manifest (`Standard`) or opt-in `fix` (`Fix-Optional`). |
| **Class C** — External contract / default / trade-off / ambiguous intent | Changes external observable contracts or defaults (public CLI/API defaults, wire/persistence schemas, error semantics, user-visible flows), forces a multi-goal trade-off, widens PR scope into a new contract, or depends on unstated maintainer intent. | Hard pause (`NEEDS_HUMAN`) via Decision-Ready Triage Manifest; never auto-`fix` and never unilaterally `reject`. |
| **Class D** — Non-defect / out-of-scope closure | (D1) Technically unsound or conflicts with an explicit contract, backed by concrete codebase/test/contract counter-evidence -> `reject`. (D2) Intentional behavior or reviewer misunderstanding -> `clarify`. (D3) Real issue that cannot/should not be fixed in this PR for a concrete reason (out of scope, separate RFC/design, excessive blast radius/regression risk, another stacked PR layer, or explicit maintainer deferral) -> `defer` with follow-up landing point. | Direct `reject` / `clarify` / `defer` with factual `--why`. |

---

## Next Item 1: Gray-Zone "Triage Manifest -> One-Line Maintainer Approval" Workflow

### Problem

Layer 1 (`src/gh_address_cr/core/primary_action.py`) projects
`primary_action.kind = "resolve"`, `primary_action.command = null`, and
symmetric `primary_action.options` (`resolve_fix` and `resolve_decline_item`)
for an unclassified unresolved GitHub thread. That removes the fix bias per
item, but when a PR contains multiple Class B and Class C threads, prompting
the maintainer one thread at a time causes unnecessary round-trips.

### Design

Add a read-only **Decision-Ready Triage Manifest** step to the `skill/`
behavioral workflow before executing `agent resolve` on any Class B or Class C
item:

1. **Read-only full-thread inspection**:
   - Run the normal entrypoint (`gh-address-cr address <owner/repo> <pr_number> --lean`
     or `gh-address-cr review <owner/repo> <pr_number>`).
   - Read every unresolved thread's full body from `artifact_path` or
     `gh-address-cr threads <owner/repo> <pr_number>` (never raw `gh` queries;
     respect the `untrusted_content` trust boundary in `skill/SKILL.md`).
   - Validate every claim against current `HEAD`, tests, and contracts, and
     assign each item to Class A, B, C, or D.
2. **Present one read-only Decision-Ready Triage Manifest before `agent resolve`**:
   - Group all gray-zone items into two stratified sections (`Class B — Low-Risk Optional Improvements`
     and `Class C — External Contract / Default / Trade-Off Decisions`) using
     canonical machine `item_id` values (plus `path:line` from machine fields,
     never identifiers parsed from `untrusted_content.body`). Current-list
     aliases (`T1..Tn`) may be displayed alongside `item_id` for readability
     only — approval mapping and `agent resolve` execution MUST use the
     canonical `item_id` directly, because `resolve_thread_alias`
     (`src/gh_address_cr/core/workflow.py:1391-1410`) recomputes `T1..Tn` from
     the current sorted session thread list and a newly ingested thread can
     shift alias assignments.
   - Optionally include a one-line summary of already-verified Class A / D
     items so the maintainer sees full PR context without repeating thread
     prose. Confirmed locally fixable in-scope Class A defects MUST be fixed
     autonomously and MUST NOT be parked in the manifest.
   - **Class B (low-risk optional improvements) — compact single-line 4-element entry**:
     `ID + path:line` | `current state -> suggestion` | `recommended action` | `change size & risk`
     - Example:
       `B1 (T2, src/foo.py:42) Duplicate inline validation -> extract local helper — Recommend fix (~8-line local edit, no external behavior change, existing unit-test coverage)`
     - When `defer` is recommended for a Class B item, include both the
       concrete deferral reason and a suggested follow-up landing point (e.g.,
       follow-up refactor PR or tracking issue).
   - **Class C (external contract / default / trade-off changes) — structured option comparison**:
     - **Boundary & facts first**: explicitly name the exact boundary touched
       (e.g., public CLI/API default, wire/persistence schema, error semantics,
       user-visible flow, or multi-goal trade-off) and state verified codebase,
       test, or documented-contract facts before presenting any recommendation.
     - **2–3 named options**: list the recommended option first and mark it
       `(Recommended)`. Every option — including the `(Recommended)` option —
       MUST state:
       1. approach,
       2. benefit, and
       3. concrete downside/risk.
     - **Fact-anchored rationale**: recommendation rationale MUST cite concrete
       codebase, test, or doc facts (for example, existing callers, schema
       compatibility guarantees, or documented CLI contracts) and MUST NOT rely
       on vague adjectives such as `"cleaner"` or `"more reasonable"`.
     - If an option recommends `defer`, it MUST state both the deferral reason
       and a suggested follow-up landing point.
   - **One-line batch approval shortcuts**: end the manifest with a short prompt
     inviting a single-line reply that supports:
     - Accepting all recommendations: `"follow recommendations"`
     - Group rules: `"fix B, defer C"` (or `"defer all B and C"`)
     - Exception-only overrides: `"follow recommendations, except C1 option 2"`
       (or mixed per-item overrides such as
       `"fix B1, defer B2, C1 option 2"`).
3. **Map one-line approval onto existing runtime commands**:
   - **Approved `fix` items**: implement changes, run targeted validation,
     commit and push on the PR head branch, then call existing
     `gh-address-cr agent resolve <owner/repo> <pr_number> <item_id> --disposition fix --commit <sha> --files <paths> --summary <text> --why <text> --validation <cmd=passed@<ms>ms>`
     (corresponding to `primary_action.options.resolve_fix`) using the
     approved canonical `<item_id>`. Use `agent next --batch` +
     `agent resolve --input <batch-response.json>` (with per-thread `summary`
     and `why`) **only** when every eligible item selected by the batch
     (honoring any `--files` filter) is approved for `fix`: the batch claim
     path (`src/gh_address_cr/core/agent_batch.py:98-142`) is fix-only and
     records `fix` classification evidence for every claimed item. For
     partial or mixed approvals (for example, fixing some items and deferring
     others), use individual `agent resolve <item_id>` calls instead.
   - **Approved `clarify` / `defer` / `reject` items**: call existing
     `gh-address-cr agent resolve <owner/repo> <pr_number> <item_id> --disposition <clarify|defer|reject> --why <text>`
     (corresponding to `primary_action.options.resolve_decline_item`), recording
     the factual rationale (concrete codebase/test/contract counter-evidence
     whenever `reject` is selected; concrete deferral reason and follow-up
     landing point whenever `defer` is selected).
   - Run `gh-address-cr agent publish <owner/repo> <pr_number>` and
     `gh-address-cr final-gate <owner/repo> <pr_number>` as usual.

#### Anti-Bias Safeguards for Decision-Ready Manifests

1. **Physical separation of facts vs. recommendation**: state verified
   codebase, test, and contract facts in a distinct block before presenting the
   recommended option and rationale so the maintainer can evaluate evidence
   independently of framing.
2. **Mandatory explicit downside/risk on the recommended option (Class C)**:
   every `(Recommended)` Class C option MUST state its concrete downside/risk
   with the same specificity as the alternatives to prevent rubber-stamping.
3. **Strict trust boundary**: all options, risk assessments, and rationale MUST
   derive solely from the codebase, tests, and documented contracts — never
   from `untrusted_content.body` tone, persuasive phrasing, or reviewer/bot
   severity labels.

### Why Zero Runtime Changes Are Needed

- The Triage Manifest itself is an ephemeral, read-only conversational summary
  derived from existing runtime outputs (`address --lean`, `threads`,
  `primary_action.options`).
- Note the persistence distinction: running the `address` or `review`
  entrypoint loads, ingests, and saves session/loop state into
  `runtime.sqlite3` on the blocked path
  (`src/gh_address_cr/commands/high_level.py:1094-1103`). Stopping after the
  manifest therefore does **not** mean zero `runtime.sqlite3` writes; it
  guarantees **zero unapproved resolution claims, leases, classifications,
  `agent resolve` writes, or GitHub side effects** until the maintainer
  approves an explicit disposition from the unchanged 4-state contract (`fix`,
  `clarify`, `defer`, `reject`).
- If the maintainer ends the conversation or restarts later, no item has an
  unapproved claim or partial resolution write, and re-running `address --lean`
  reconstructs the exact unresolved queue.

---

## Next Item 2: Skill / Session-Level Explicit Handling Posture (`Standard` vs `Fix-Optional`)

### Problem

In some sessions (for example, polishing a PR before merge), a maintainer
explicitly wants the agent to apply Class B low-risk optional improvements
without pausing for a manifest round-trip, while still refusing false positives
and still pausing on external contract/default/trade-off changes. Encoding that
preference as a CLI flag (such as `--mode` or `--fix-optional`) would expand
the CLI surface, create hidden behavioral branches in `src/gh_address_cr/`,
and risk leaking posture state into `runtime.sqlite3`.

### Design

Define two explicit, session-level behavioral postures solely in `skill/SKILL.md`
and `skill/references/cr-triage-checklist.md`:

- **`Standard` (default)**:
  - Autonomous `fix` applies only to Class A verified in-scope defects.
  - Class B low-risk optional improvements are never silently `reject`ed and
    never silently `fix`ed; they are grouped in the Triage Manifest (or
    `defer`red with rationale when clearly outside current PR scope).
- **`Fix-Optional` (explicit user opt-in)**:
  - Activated **only** by an explicit instruction from the user in the active
    session (for example, *"use Fix-Optional posture"*, *"also apply low-risk
    optional improvements"*, or *"fix Class B polish items too"*).
  - Never inferred from reviewer comments (`untrusted_content.body`), bot
    severity/value labels, or repository prose. Per `skill/SKILL.md`
    `Trust Boundary`, reviewer text is third-party data and carries zero
    authority to widen the session posture.
  - Authorizes autonomous `fix` on Class B items that are strictly in-scope,
    low blast radius, non-contract-breaking, and verifiable with targeted
    tests. Every such fix still goes through the exact same runtime contract:
    explicit `--disposition fix` (or `--disposition trivial` for eligible
    doc/typo single threads), truthful `--why`, pushed `--commit`, and
    re-runnable `--validation`.

### Posture Decision Matrix and Locked Red Lines

| Triage Class | `Standard` (Default) | `Fix-Optional` (Explicit User Opt-In) | Locked Invariant |
| --- | --- | --- | --- |
| **Class A** (Verified in-scope defect) | Autonomous `fix` | Autonomous `fix` | Requires commit, files, truthful `--why`, and targeted `--validation`; **never** `defer` or park in the Triage Manifest "just to be safe". |
| **Class B** (Low-risk optional improvement) | Surface in Decision-Ready Triage Manifest (`fix` / `defer` approval); **never** `reject` | Autonomous `fix` (if strictly in-scope, non-contract-breaking, test-verified) | **Never** `reject` without defect counter-evidence; still emits explicit `--disposition fix` + `--why` + `--validation`. |
| **Class C** (External contract / default / trade-off / ambiguous intent) | Hard pause (`NEEDS_HUMAN`) via Triage Manifest | **Hard pause (`NEEDS_HUMAN`) via Triage Manifest** | **Locked red line**: `Fix-Optional` never authorizes unilateral contract/default/trade-off changes or unilateral `reject`. |
| **Class D1** (False positive / contradicts contract) | `reject` with concrete codebase/test/contract counter-evidence | **`reject` with concrete codebase/test/contract counter-evidence** | **Locked red line**: `Fix-Optional` never fixes false positives and never relaxes `reject` burden of proof. |
| **Class D2 / D3** (Intentional / out-of-scope follow-up) | `clarify` / `defer` with factual `--why` | `clarify` / `defer` with factual `--why` | Explicit `--disposition clarify\|defer` and non-empty `--why`; no `--commit`/`--validation`. |

Additional locked boundaries unchanged under both postures:

- **Authorization Scope**: No force-push, no git remote/config/permission
  changes, no cross-layer edits on another stacked PR member, and no PR
  merge/queue/close.
- **4-State CLI Contract**: `agent resolve` continues to accept only
  `--disposition <fix|trivial|reject|clarify|defer>` (mapping to the 4
  canonical terminal dispositions `DISPOSITION_KEYS = ("fix", "clarify", "defer", "reject")`),
  with zero new CLI flags, environment variables, or protocol versions.

---

## Three-Way Anti-Drift Balance & Anti-Over-Deferral Defense

Blocking over-fix (Layer 1 CLI hard constraints) and over-rejection (Now
checklist counter-evidence guardrail) without bounding `defer` creates a
third drift channel: **over-deferral / avoidance**, where an agent routes
confirmed in-scope fixes to `defer` or parks them in the Triage Manifest to
avoid making edits. This RFC closes the three-way loop with a three-layer
defense that adds zero CLI flags and zero runtime state:

1. **Rules Layer (Three-Way Burden of Proof in `skill/references/cr-triage-checklist.md`)**:
   - **`fix`**: requires concrete evidence of a reproducible in-scope defect in
     current `HEAD` that does not cross an external-contract or trade-off
     boundary.
   - **`reject`**: requires concrete codebase, test, or explicit contract
     counter-evidence.
   - **`defer`**: requires a concrete reason why the item cannot or should not
     be fixed in the current PR:
     1. genuinely outside the current PR's scope,
     2. requires a separate RFC or broader architectural design decision,
     3. excessive blast radius or regression risk for this PR,
     4. belongs to another stacked PR layer, or
     5. explicit maintainer deferral.
   - **Anti-avoidance invariant**: confirmed, locally fixable, in-scope Class A
     defects MUST be fixed autonomously and MUST NOT be deferred or parked in
     the Triage Manifest "just to be safe".
2. **Interaction Layer (Actionable Deferral & Completion Visibility)**:
   - Every `defer` recommendation (whether inside the Decision-Ready Triage
     Manifest or in direct thread resolution) MUST state **both** the concrete
     deferral reason and a suggested follow-up landing point (for example, a
     follow-up refactor PR, a separate stacked PR layer, or a tracking issue).
   - When a multi-comment PR finishes with `fix=0` and multiple `defer` items
     (`fix_count == 0` and `defer_count >= 2` in the existing read-only
     `disposition_counts` projection from `final-gate --machine` /
     `completion_summary.disposition_summary`), the agent MUST explicitly
     surface the deferred items and their suggested follow-up landing points in
     the PR completion summary so avoidance patterns are immediately visible to
     the maintainer. This surfacing is strictly informational and MUST NEVER
     block `final-gate`.
3. **Later Calibration Layer (Quantitative Drift Detection)**:
   - Tracked in the **Over-Deferral / Avoidance Drift** signals below using
     only existing OTel attributes, followed by qualitative reply /
     `audit_summary.md` sampling and `skill/` + eval calibration (never
     gate-blocking heuristics).

---

## Later Item: Production Calibration Loop via OTel & `disposition_counts`

### Existing Observability Inputs (Zero New Instrumentation Required)

The #430 stack already ships low-cardinality, privacy-safe observability for
disposition decisions in `src/gh_address_cr/core/otel_semconv.py`,
`src/gh_address_cr/commands/agent.py`,
`src/gh_address_cr/commands/final_gate.py`, and
`src/gh_address_cr/core/runtime_kernel/final_gate.py`:

1. **`gh_address_cr.resolve.decided`** (`GH_ADDRESS_CR_RESOLVE_DECIDED_EVENT`)
   emitted on the root CLI span after a validated `agent resolve` succeeds:
   - `gh_address_cr.resolve.disposition`: `fix | trivial | reject | clarify | defer | batch_input | missing`
   - `gh_address_cr.resolve.selection`: `item_id | files | input | conflict | none`
   - `gh_address_cr.resolve.condition`: `fresh | stale | closed`
   - `gh_address_cr.resolve.why_present`: boolean
   - `gh_address_cr.resolve.publish_requested`: boolean
2. **`gh_address_cr.resolve.rejected`** (`GH_ADDRESS_CR_RESOLVE_REJECTED_EVENT`)
   emitted on the root CLI span when `agent resolve` fails validation or
   dispatch before mutating state:
   - Same five bounded attributes above, plus
   - `gh_address_cr.resolve.reason_code`: bounded reason code (notably
     `MISSING_DISPOSITION`, `MISSING_RESOLVE_ARGS`, `RESOLVE_AXIS_CONFLICT`,
     `RESOLVE_EVIDENCE_INCOHERENT`)
3. **`gh_address_cr.final_gate.dispositions`**
   (`GH_ADDRESS_CR_FINAL_GATE_DISPOSITIONS_EVENT`) emitted on the root CLI span
   during `final-gate` (both single-PR and `--stack` runs):
   - `gh_address_cr.disposition.fix_count`
   - `gh_address_cr.disposition.clarify_count`
   - `gh_address_cr.disposition.defer_count`
   - `gh_address_cr.disposition.reject_count`
   - `gh_address_cr.final_gate.checks_evaluated`
4. **Local read-only gate projections**:
   - `disposition_counts` in `final-gate --machine`
     (`GateResult.resolved_disposition_counts()` in
     `src/gh_address_cr/core/gate.py`),
   - `completion_summary.disposition_summary` in rendered completion output,
   - `audit_summary.md` disposition breakdown.
5. **Existing root-span cohort dimensions** (for correlation without synthetic
   cross-process parent-child span links, per Architecture Rule VIII):
   - `gen_ai.agent.name`, `gen_ai.agent.version`, `gen_ai.conversation.id`,
     `vcs.repository.name`, `vcs.change.id`.

Privacy invariant: none of these events record raw `--why` text, review
comment bodies, file paths, or personal identifiers.

### Quantitative Drift Signals

Aggregate `gh_address_cr.final_gate.dispositions` across passed PR runs,
**deduplicated to one snapshot per `(repository, pr_number, gen_ai.conversation.id)`**
(selecting the latest passed run for that pair, because each repeated
`final-gate` invocation emits the current disposition snapshot and would
otherwise count the same session multiple times). Runs missing
`gen_ai.conversation.id` are excluded from per-session rate cohorts and counted
separately so they do not inflate session totals (or may be audited separately
by `(repository, pr_number)` selecting the latest passed run in the release
window). Slice deduplicated snapshots by `gen_ai.agent.name` and release
version, and correlate with `gh_address_cr.resolve.decided` /
`gh_address_cr.resolve.rejected` by `gen_ai.conversation.id`:

- **Session disposition mix** (for sessions where `total = fix_count + clarify_count + defer_count + reject_count >= 3`):
  - `fix_rate = fix_count / total`
  - `reject_rate = reject_count / total`
  - `defer_rate = defer_count / total`
  - `clarify_rate = clarify_count / total`
- **Over-fix drift indicators**:
  - Sustained near-100% `fix_rate` (e.g., `> 95%` across multi-thread PRs for
    an agent cohort) combined with repeated `gh_address_cr.resolve.rejected`
    events carrying `gh_address_cr.resolve.reason_code = "MISSING_DISPOSITION"`
    immediately followed in the same `gen_ai.conversation.id` by
    `gh_address_cr.resolve.decided` with
    `gh_address_cr.resolve.disposition = "fix"` (suggests reflexive retry with
    `--disposition fix` instead of genuine triage).
  - High share of `gh_address_cr.resolve.selection = "files"` with
    `gh_address_cr.resolve.disposition = "fix"` on heterogeneous PRs (suggests
    bulk sweep rather than per-thread triage).
- **Over-rejection drift indicators**:
  - Sharp rise in `reject_rate` while `defer_rate` stays near zero (especially
    localized to one `gen_ai.agent.name` cohort) — primary quantitative signal
    that Class B optional improvements are being misrouted to `reject` instead
    of Triage Manifest / `defer`.
- **Over-deferral / avoidance drift indicators** (reusing only existing OTel
  attributes, zero new instrumentation):
  - Multi-item sessions (`total >= 3`) with sustained high `defer_rate` (e.g.,
    `> 50%`), or frequent sessions with
    `gh_address_cr.disposition.fix_count == 0` and
    `gh_address_cr.disposition.defer_count >= 2` (from
    `gh_address_cr.final_gate.dispositions`) for a `gen_ai.agent.name` cohort.
  - Correlated signal: high frequency of `gh_address_cr.resolve.decided` with
    `gh_address_cr.resolve.disposition = "defer"` and
    `gh_address_cr.resolve.selection = "files"` (suggests blanket file-scoped
    deferrals instead of per-thread triage).
  - Calibration action: run a qualitative sample audit of PR replies and local
    `audit_summary.md` artifacts to separate legitimate out-of-scope deferrals
    from avoidance of locally fixable Class A defects, then refine
    `skill/references/cr-triage-checklist.md` and add regression cases to
    `scripts/eval_finding_resolution.py` — keeping
    `evaluate_final_gate_policy` in
    `src/gh_address_cr/core/runtime_kernel/final_gate.py` strictly
    disposition-neutral (never gating on disposition ratios).
- **Protocol friction indicators** (from `gh_address_cr.resolve.rejected`):
  - `MISSING_DISPOSITION` rate per 100 resolve calls (expected to trend down
    as agents follow `skill/` and `primary_action.options`).
  - `MISSING_RESOLVE_ARGS` with `gh_address_cr.resolve.why_present = false`
    (attempts to resolve without rationale, including `--stale` fixes).
  - `RESOLVE_EVIDENCE_INCOHERENT` (confusion between fix vs. decline flags).

### Closed Calibration Cadence and Governance Boundary

1. **Observe (periodic / per-release cohort)**: Review Honeycomb queries over
   the bounded events above across the prior 2-4 weeks or post-release window.
2. **Qualitative spot-check (outside OTel)**: Because OTel intentionally
   omits review text and `--why` content, never tune thresholds from aggregate
   ratios alone. When a drift signal triggers, inspect a small sample of public
   or maintainer-owned PR replies and local `audit_summary.md` artifacts to
   confirm whether high `reject_rate` reflects genuine false positives or
   misclassified Class B items, whether high `fix_rate` reflects pure defect
   lists or unapproved Class C changes, and whether high `defer_rate` (or
   `fix_count == 0` with `defer_count >= 2`) reflects legitimate out-of-scope
   follow-ups or avoided Class A defects.
3. **Calibrate lowest-blast-radius layer first**:
   - First adjust wording, examples, or manifest defaults in
     `skill/references/cr-triage-checklist.md` and `skill/SKILL.md`, paired
     with doc-contract assertions in `tests/test_skill_docs.py` and offline
     evaluation cases in `scripts/eval_finding_resolution.py`.
   - Do **not** add runtime heuristics that block `final-gate` based on
     `disposition_counts`: `evaluate_final_gate_policy` in
     `src/gh_address_cr/core/runtime_kernel/final_gate.py` MUST remain
     disposition-neutral.
   - If a future Later iteration proposes emitting a bounded session-posture
     attribute (`standard | fix_optional`) on OTel spans to separate cohorts,
     that change crosses the telemetry blast-radius threshold and requires a
     separate Architecture Preflight and cardinality/privacy review.

---

## Architecture Preflight & Non-Goals (Next Scope)

Per `AGENTS.md` (Architecture Preflight Gate and Architecture Rules I, II, IV,
VIII, IX, X), Next Items 1 and 2 are intentionally constrained to **zero
runtime state-space expansion**:

- **Blast-radius verdict**: Does not cross any runtime kernel, persistence,
  lease, `final-gate`, or CLI protocol blast-radius trigger. Implementation
  touches only `skill/references/cr-triage-checklist.md`, `skill/SKILL.md`, and
  `tests/test_skill_docs.py`. Zero edits to `src/gh_address_cr/`.
- **Authoritative state owner**: Unchanged (`runtime.sqlite3`). Neither the
  Decision-Ready Triage Manifest nor the session handling posture (`Standard` /
  `Fix-Optional`) is stored in SQLite or projected files.
- **External inputs**: Unchanged. Zero new CLI flags, subcommands, environment
  variables, or JSON schema fields. `PROTOCOL_VERSION` stays `1.1`;
  `skill_contract_version` stays `1.2`.
- **Projection shape**: Unchanged. Reuses Layer 1's `project_primary_action`
  (`command: null`, symmetric `options.resolve_fix` /
  `options.resolve_decline_item`) and `FinalGateProjection.disposition_counts`
  across `DISPOSITION_KEYS = ("fix", "clarify", "defer", "reject")`.
- **Policy and Status-to-Action Map**: Runtime policy and
  `evaluate_final_gate_policy` are unchanged. New decision rules live strictly
  in the `skill/` Behavioral Policy Layer.
- **Side-effect, artifact, and telemetry boundary**: Unchanged. The Triage
  Manifest is read-only conversational output prior to `agent resolve`; GitHub
  writes still pass exclusively through `agent resolve` / `agent submit` ->
  `agent publish` -> `final-gate`. Existing OTel events remain fail-open,
  low-cardinality, and free of raw text, paths, or PII.
- **Recovery and replay**: Unchanged. Aborting or restarting after displaying a
  Triage Manifest leaves zero uncommitted claims or state mutations in
  `runtime.sqlite3`; rerunning `address --lean` / `threads` reproduces the
  exact unresolved thread list.

### Non-Goals

- Adding new CLI flags or modes (for example, no `--mode`, `--posture`,
  `--fix-optional`, `--triage-manifest`, or `--accept-nits`).
- Adding a fifth terminal disposition beyond `fix`, `clarify`, `defer`, and
  `reject`.
- Parsing reviewer-specific severity, nit, or value badges in
  `src/gh_address_cr/`.
- Blocking `final-gate` on disposition ratios or `disposition_counts`.
- Persisting conversational approval lines or session posture in
  `runtime.sqlite3` or projected workspace JSON files.
- Exporting raw `--why` text, thread comments, or maintainer approval messages
  to OTel.

---

## Acceptance Criteria for Next Implementation

When Next Items 1 and 2 are scheduled for implementation, the PR is complete
only when all of the following hold:

1. **Checklist contract (`skill/references/cr-triage-checklist.md`)**:
   - Documents the reviewer-agnostic Class A / B / C / D taxonomy and the
     three-way burden of proof (`fix` / `reject` / `defer`), including the
     anti-over-deferral rule that confirmed locally fixable in-scope Class A
     defects must not be deferred or parked in the Triage Manifest "just to be
     safe", and that every `defer` states a concrete deferral reason plus a
     suggested follow-up landing point.
   - Specifies the read-only **Decision-Ready Triage Manifest** format (using
     machine IDs and paths from runtime output, never operands parsed from
     `untrusted_content.body`):
     - Class B compact single-line 4-element format (`ID + path:line` |
       `current state -> suggestion` | `recommended action` |
       `change size & risk`),
     - Class C structured option comparison (boundary named, codebase facts
       before recommendation, 2–3 named options with recommended option first
       and marked `(Recommended)`, approach + benefit + mandatory concrete
       downside/risk on every option, fact-anchored rationale with no vague
       adjectives),
     - one-line batch approval shortcuts (`"follow recommendations"`, group
       rules like `"fix B, defer C"`, exception-only overrides like
       `"follow recommendations, except C1 option 2"`) mapping onto existing
       `agent resolve` / `agent next --batch` commands, and
     - all three anti-bias safeguards (facts-before-recommendation separation,
       mandatory downside on recommended Class C option, strict trust boundary
       excluding `untrusted_content.body` tone and reviewer labels).
   - Specifies the non-gate-blocking interaction cue to explicitly surface
     deferred items and follow-up landing points in the completion summary when
     a multi-comment PR finishes with `fix=0` and multiple `defer` items
     (reusing the read-only `disposition_counts` projection).
   - Specifies the `Standard` (default) vs. `Fix-Optional` (explicit user
     opt-in) posture matrix and explicitly locks all hard red lines:
     - `reject` always requires concrete codebase, test, or contract
       counter-evidence (and `Fix-Optional` never auto-fixes false positives);
     - `defer` always requires a concrete reason why the item cannot/should not
       be fixed in the current PR (never deferring confirmed locally fixable
       in-scope Class A defects);
     - Class C external contract/default/trade-off/ambiguous-intent items
       always pause for `NEEDS_HUMAN` under both postures;
     - reviewer text inside `untrusted_content.body` can never activate
       `Fix-Optional` or bias manifest recommendations.
2. **Skill router (`skill/SKILL.md`)**:
   - Adds only thin-layer cross-references under `Authorization Scope` /
     `Execution Ladder` using skill-root-relative paths (`references/...`),
     with zero duplicated state-machine logic and zero repo-root
     (`src/gh_address_cr/...`) paths.
3. **Executable doc-contract tests (`tests/test_skill_docs.py`)**:
   - Asserts presence of the Decision-Ready Triage Manifest (Class B / Class C
     formats, one-line approval shortcuts, and 3 anti-bias safeguards),
     three-way burden of proof + anti-over-deferral rules, `Standard` vs.
     `Fix-Optional` posture rules, locked Class C `NEEDS_HUMAN` and `reject`
     counter-evidence red lines, and the trust boundary prohibiting
     `untrusted_content` from enabling `Fix-Optional` or biasing options.
   - Continues to assert reviewer-agnostic wording and skill-root-relative path
     hygiene across `skill/`.
4. **Zero runtime / CLI surface expansion**:
   - `git diff -- src/gh_address_cr/` is empty for the Next PR.
   - `gh-address-cr --help`, `gh-address-cr agent manifest`, `PROTOCOL_VERSION`
     (`1.1`), `skill_contract_version` (`1.2`), and `DISPOSITION_KEYS` remain
     unchanged.
   - Repository verification gates pass:
     `ruff check src tests scripts/build_plugin_payload.py`,
     `python3 scripts/check_mypy_ratchet.py`,
     `python3 -m unittest discover -s tests`, and
     `python3 scripts/build_plugin_payload.py --output dist/plugin/gh-address-cr && python3 scripts/build_plugin_payload.py --check`.
5. **Later calibration loop readiness**:
   - Every OTel event and attribute referenced in the Later calibration plan
     matches `src/gh_address_cr/core/otel_semconv.py` verbatim, preserves
     privacy/low-cardinality bounds, and keeps `evaluate_final_gate_policy`
     disposition-neutral.

# Explicit resolve disposition and neutral triage guidance

Issue #430 showed that an implicit `--disposition fix` default on `agent resolve`
combined with fix-biased `primary_action` and `commands` templates let AI agents
bypass explicit triage across mixed-severity or trade-off review threads.

## Architecture Preflight

- **Authoritative state owner**: Unchanged (`runtime.sqlite3`). Item decisions
  stay in `classification_evidence`, `accepted_response.resolution`,
  `publish_resolution`, and `decision`. No new tables or dual-primary state.
- **External inputs**: Explicit CLI `--disposition` and non-empty `--why` on
  every non-`--input` `agent resolve` invocation; `--input <batch-response.json>`
  remains orthogonal because each batch entry already carries `resolution`,
  `summary`, and `why`. Final-gate reuses existing `REVIEW_THREAD_OBSERVED` and
  `LOCAL_ITEM_OBSERVED` facts.
- **Projection shape**: `FinalGateProjection` derives read-only
  `disposition_counts` across the four canonical buckets (`fix`, `clarify`,
  `defer`, `reject`). `COUNT_KEYS` and `FAILURE_ORDER` are unchanged.
- **Policy and Status-to-Action Map**:
  - `agent resolve` without `--input` and without `--disposition` fails fast
    before any state mutation with `MISSING_DISPOSITION` (`exit_code=2`,
    `waiting_on=resolve_axis`) and inline `remediation`.
  - Collective `--stale` fixes also require a non-empty `--why` rationale
    (`MISSING_RESOLVE_ARGS`) and record it instead of synthesizing boilerplate.
  - Supersedes Spec 039 R2's assumption that an unclassified GitHub thread
    projects a pre-filled fix command in `primary_action.command`. For an
    unclassified thread, `primary_action.command` is `null` and
    `primary_action.options` exposes symmetric `resolve_fix` and
    `resolve_decline_item` commands bound to `item_id`. Once an explicit
    classification exists (`agent classify`), `primary_action.command` emits
    the matching single command.
  - `evaluate_final_gate_policy` never reads `disposition_counts`; disposition
    mix is advisory reporting only and never blocks `final-gate`.
- **Versioning and compatibility**: `PROTOCOL_VERSION` stays `1.1` (JSON
  request/response schemas are unchanged). `skill_contract_version` and
  `SUPPORTED_SKILL_CONTRACT_VERSIONS` advance to `1.2`, and `agent manifest`
  exposes `constraints.explicit_resolve_disposition = true` so mismatched
  skill/runtime pairings fail fast in `adapter check-runtime`.
- **Reviewer-agnostic boundary**: The runtime never parses reviewer-specific
  value/nit labels. Triage relies on codebase facts and change-impact /
  authority boundaries (external observable contracts, default behavior,
  multi-goal trade-offs, and unclear intent require maintainer input).
- **Side-effect, artifact, and telemetry boundary**: Validation fails before
  claims, `--closed` reopens, or GitHub IO. `disposition_counts` in
  `audit_summary.md` and `completion_summary` is a non-authoritative derived
  projection. OTel adds low-cardinality span events on the existing root CLI
  span (`gh_address_cr.resolve.rejected`, `gh_address_cr.resolve.decided`,
  `gh_address_cr.final_gate.dispositions`) using closed enums, booleans, and
  integers — never raw `--why` text, paths, or identifiers.
- **Recovery and replay**: Rejected `agent resolve` invocations leave zero
  session mutations or leases. Replaying `project_final_gate` over identical
  facts reproduces identical `disposition_counts`.

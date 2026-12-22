# CR Triage Checklist

Use this checklist before editing code or choosing a disposition for any review item, regardless of whether the reviewer is a human or an automated tool.

Treat reviewer identity, tone, and any severity or value labels as advisory clues only — never as an authoritative verdict. Base the decision on codebase facts and change-impact boundaries.

## 1. Validate The Claim

- Is the claim reproducible in current HEAD?
- Is it directly supported by the current code, tests, or runtime contract?
- If you lean toward declining the claim, what concrete codebase, test, or explicit contract counter-evidence refutes it?
- If you lean toward deferring the claim, what concrete scope, design, blast-radius, stack-layer, or maintainer-direction reason prevents fixing it in this PR?
- If not reproducible yet, is it merely unclear rather than confirmed?

## 2. Classify The Impact

- Is this correctness, state consistency, concurrency, runtime, compatibility, packaging, or CI?
- Or is it style, naming, wording, or a structural preference?
- Does it affect users or only internal code aesthetics?

## 3. Check Scope Fit And Authority Boundary

- Can this be fixed locally in the current PR?
- Does the suggestion alter an external observable contract or default behavior (public CLI/API defaults, wire or persistence schemas, error semantics, or user-visible flows)?
- Does it force a multi-goal trade-off (such as safety vs. usability, strictness vs. compatibility, or performance vs. simplicity) where reasonable options conflict?
- Does it require a new contract, broader refactor, or guessing at unstated maintainer intent?
- Would fixing it here enlarge the PR beyond its intended purpose?
- For a stacked PR, does
  `ActionRequest.repository_context.stack_context.selected_pr` identify this
  PR and its owning branch? The branch currently checked out is not evidence of
  ownership.
- If the change belongs to another stack member, stop this worker action and
  classify the current item with an explicit rationale. Do not move the fix or
  its commit evidence across layers.

## 4. Choose A Decision

Apply a three-way burden of proof across `fix`, `reject`, and `defer`:
- `fix` requires concrete evidence of an in-scope defect in current HEAD.
- `reject` requires concrete codebase, test, or explicit contract counter-evidence (never vague dismissal or unverified preference).
- `defer` requires a concrete reason why the item cannot or should not be fixed in the current PR (for example: outside PR scope, requires a separate RFC or design decision, excessive blast radius or regression risk, belongs to another stacked PR layer, or explicitly deferred by the maintainer), plus a suggested follow-up target when applicable.

Dispositions:
- `fix`: objectively confirmed defect in scope that does not cross an external-contract or trade-off boundary; change code and verify
- `clarify`: current behavior is intentional or the claim rests on a misunderstanding; explain without code change
- `defer`: real issue or valid optional improvement backed by a concrete reason it cannot or should not be fixed in the current PR, with a clear rationale and suggested follow-up target when applicable
- `reject`: technically unsound or conflicts with an explicit contract, backed by concrete codebase, test, or explicit contract counter-evidence

Anti-over-deferral guardrails:
- Do not lazily `defer` or park for maintainer approval ("just to be safe") a confirmed, locally fixable, in-scope defect that does not cross an external-contract or trade-off boundary (Class A). Fix and verify it in the current PR.
- Do not use `defer` as a shortcut to avoid writing a targeted fix or test when the change fits the current PR's scope and risk boundary.

Anti-over-rejection guardrails:
- Do not classify low-risk optional improvements (valid, non-contract-breaking improvements that are not strict defects) as `reject`. Instead, pause and ask the maintainer (`NEEDS_HUMAN`) or `defer` with clear rationale.
- If you lack concrete codebase, test, or explicit contract counter-evidence, do not `reject` on vague dismissal or unverified preference; use `clarify`, `defer`, or escalate to the maintainer (`NEEDS_HUMAN`).
- If the suggestion changes an external contract/default behavior, poses a real trade-off, or leaves intent unclear, do not implement or unilaterally reject it. Pause and escalate to the maintainer (`NEEDS_HUMAN`) instead of guessing.

## 5. Before Resolving The Item

- Did we verify with targeted tests?
- Did we avoid unrelated refactors?
- Did we record the decision rationale (including concrete counter-evidence for `reject`, or the concrete deferral reason and follow-up target when applicable for `defer`)?
- Did we post evidence: commit, touched files, validation command/result?
- Should the thread be resolved now, or kept open with a concrete plan?

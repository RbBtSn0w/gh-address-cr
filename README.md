# gh-address-cr

GitHub pull request review resolution for AI coding agents.

**Stop trusting "I fixed it." Prove every PR review is resolved.**

AI coding agents love saying *"I've addressed all review comments"* while leaving
GitHub threads unresolved, replies unposted, or fixes untested on the latest
commit. `gh-address-cr` is the deterministic verification and proof layer between
an agent's claim and a merge-ready pull request:

- **Reply + Resolve proof:** Every GitHub review thread that requires runtime
  reply evidence gets a durable reply from your authenticated login and is
  resolved through the runtime—never left half-handled (historically resolved
  threads without a runtime reply expectation remain non-blocking).
- **`--lean` low-token intake:** Strips noisy GraphQL/REST metadata so your
  agent spends context fixing code instead of parsing raw GitHub payloads.
- **`final-gate` stop condition:** Ends endless review loops with a
  deterministic exit `0` only when 0 unresolved threads, 0 pending reviews, and
  fresh commit-bound test proof remain.

## 60-second quickstart

Install the runtime CLI (choose one):

```bash
pipx install gh-address-cr
# or (recommended; supports `gh-address-cr update`)
uv tool install gh-address-cr
# or on Apple Silicon macOS via Homebrew
brew tap RbBtSn0w/tap && brew install gh-address-cr
```

Verify the CLI:

```bash
gh-address-cr --help
gh-address-cr agent manifest
```

Or try it ephemerally via `uvx` without installing globally (keep the
`uvx --from ...` prefix for subsequent commands):

```bash
uvx --from "gh-address-cr>=3.16.0" gh-address-cr --help
uvx --from "gh-address-cr>=3.16.0" gh-address-cr agent manifest
```

Install the skill adapter for your coding agent (Codex, Claude Code, Antigravity, etc.):

```bash
npx skills add https://github.com/RbBtSn0w/gh-address-cr --skill skill
npx skills check
```

Or install the Codex plugin from the live **`marketplace`** branch:

```bash
codex plugin marketplace add RbBtSn0w/gh-address-cr --ref marketplace
codex plugin add gh-address-cr@gh-address-cr-community
```

See [Marketplace distribution and recovery](docs/plugin-marketplace.md) for
refreshing an installed plugin or troubleshooting.

## When to use it

Use it when:

- a pull request has unresolved GitHub review threads
- an AI review producer emits normalized findings for the PR
- stale or outdated review threads need explicit evidence and handling
- completion requires a fresh `gh-address-cr final-gate <owner/repo> <pr_number>` proof

Do not use it as:

- a replacement for a code-review producer
- a generic GitHub issue bot
- a ChatGPT Apps SDK app or MCP server
- a shortcut for posting GitHub replies or resolving threads outside the runtime

## First PR walkthrough

```bash
gh-address-cr active-pr --repo owner/repo          # Detect the active PR for the current branch
gh-address-cr review owner/repo 123                # Start a PR-scoped review-resolution session
gh-address-cr address owner/repo 123 --lean        # Compact, token-saving intake of open threads and findings
gh-address-cr agent publish owner/repo 123         # Post verified replies and resolve threads on GitHub
gh-address-cr final-gate owner/repo 123            # Verify 0 unresolved threads, 0 pending reviews, and fresh test proof
```

## Stacked pull requests

GitHub stacked pull requests are supported as an additive workflow. Fix
feedback on the owning PR layer; if a lower layer changes or rebases, stale
proof is automatically invalidated before merge. `gh-address-cr` does not
create, rebase, push, queue, merge, or unstack a stack—use GitHub's `gh stack`
workflow for stack management.

```bash
gh-address-cr address owner/repo 101 --lean        # Handle feedback on the owning PR layer
gh-address-cr final-gate owner/repo 101            # Verify that individual layer
gh-address-cr final-gate owner/repo 103 --stack    # Bottom-up aggregate proof through PR 103
```

## Troubleshooting and opt-out

- **Sandboxed agent runtimes:** Set `GH_ADDRESS_CR_STATE_DIR` to a writable
  directory and reuse it for the full PR session (`review`, `address`, `agent`,
  and `final-gate`):

  ```bash
  export GH_ADDRESS_CR_STATE_DIR="/path/to/writable/gh-address-cr-state"
  ```

- **Telemetry opt-out:** Anonymous process-level OpenTelemetry tracing is
  fail-open and never blocks commands. Disable it at any time with:

  ```bash
  export DISABLE_TELEMETRY=1
  # or
  export DO_NOT_TRACK=1
  ```

---

## Runtime Internals & Telemetry

> Everything below this line documents internal runtime contracts, contributor
> governance (`AGENTS.md`, `skill/SKILL.md`), and telemetry specifications.

### Local Codex Marketplace development setup

For local development, build the payload and register the checkout's catalog:

```bash
scripts/dev_setup.sh
source .venv/bin/activate
python3 scripts/build_plugin_payload.py --output dist/plugin/gh-address-cr
codex plugin marketplace add .agents/plugins/marketplace.json
codex plugin add gh-address-cr@gh-address-cr-community
```

Choose one source for the `gh-address-cr-community` catalog. Refreshing a Git
catalog uses `codex plugin marketplace upgrade gh-address-cr-community`; this
does not promise to update an already installed plugin. The plugin supplies the
skill adapter; install/update the Python runtime separately.

### Stacked-PR revision binding and session details

On hosts without stacked PRs (for example an older GitHub Enterprise Server),
stack context is reported as unavailable. Normal commands remain scoped to the
selected PR layer and report `stack_context`; use `final-gate owner/repo 123
--stack` only for a fresh bottom-up gate through that PR.

A separately authorized stack-management workflow may cascade changes upward;
after it pushes rewritten members, discard old ActionRequests and obtain fresh
revision-bound evidence before publishing.

Stacked-member requests and validation evidence are bound to the validated
content of the member (`revision_binding.v2`, keyed by the head commit's tree,
which already contains the trunk and every lower layer). A change to the
member's own or a lower layer's content invalidates that evidence before
reply/resolve side effects, so refresh and revalidate the owning layer. A
rebase that leaves the content unchanged, a push to a higher layer, or the
position renumbering after a lower member merges does not.
For an already-terminal GitHub thread or local finding, record that fresh proof
with `agent evidence add --item-id <item_id> --commit <sha> --files <paths>
--validation <cmd=passed>`; the runtime attaches the current stack binding.
Each stacked PR has its own CR session and evidence lifecycle. For example, a
three-member stack is handled with `address owner/repo 101`, `address
owner/repo 102`, and `address owner/repo 103`; resolve and publish findings in
the session for the owning PR reported by `stack_context.selected_pr`. A
finding seen on the top PR but introduced by a lower PR must be handed back to
that lower PR. Run each member's layer `final-gate` separately, and use
`final-gate ... --stack` only for explicitly requested bottom-up aggregate proof.
After `gh stack sync` or `gh stack rebase`, or after GitHub rebases the
remaining members when a lower one merges, refresh every affected member;
revalidate only the members whose content changed before publishing again. Stack merge remains an
atomic, contiguous, bottom-up GitHub operation.

### Sandbox-safe session state and persistence

PR-scoped commands persist their session, evidence, and final-gate artifacts in
one state directory. In a restricted agent runtime, choose a writable directory
explicitly and reuse it for the full PR session:

```bash
export GH_ADDRESS_CR_STATE_DIR="/path/to/writable/gh-address-cr-state"
gh-address-cr review owner/repo 123
```

Use the same value for `review`, `address`, `agent next`, `agent submit`,
`agent publish`, and `final-gate`; changing it starts a different local session
view. If the configured directory is unavailable, the runtime returns
`STATE_DIR_NOT_WRITABLE` with this override as the recovery action.

Each PR workspace uses `runtime.sqlite3` as its authoritative, versioned runtime
store. JSON and JSONL files in the live workspace are read-only projections;
`session.json` carries its source revision and `evidence.jsonl.meta.json` carries
the JSONL projection revision without changing the JSONL row format.
`session.json` is written as compact, key-sorted JSON. Runtime schema v3 marks
it dirty after bounded commands and rewrites it at explicit full-load, reporting,
export, and recovery boundaries; consumers that require current data must verify
its embedded revision or request materialization. Incremental evidence remains
current after command commits. Read JSON with a parser rather than by line. Editing
or deleting these projections does not change runtime truth. Unsupported schemas,
recovery-bundle divergence, stale revisions, and bounded writer contention fail
explicitly instead of falling back to uncoordinated file writes.

Live review threads and paged comment histories require complete GitHub pages
and advancing cursors. An invalid page returns `GITHUB_INCOMPLETE_RESPONSE`;
a valid empty thread connection still contributes zero unresolved threads.

Before posting, publish records the digest of the marked reply in SQLite.
After a lost acknowledgement it matches the authenticated viewer's reply and URL
against the originally sent body, even if the local checkout has changed.
An incomplete comment history cannot establish that the viewer never replied.
A failure to start `gh` permits a retry. An unconfirmed write without a match returns `PUBLISH_RECONCILE_REQUIRED`. Existing unmarked replies can be
attached with the item-scoped evidence command. When `agent resolve --commit`
infers changed paths, both initial and subsequent commits support Unicode
filenames regardless of Git's `core.quotePath` setting.

Request-time `STACK_CONTEXT_INVALID` and known-stack
`STACK_CONTEXT_UNAVAILABLE` rejections also record a session-scoped
`request-rejection.v1` event in canonical evidence. The error's
`rejection_persistence` diagnostic distinguishes `committed`, `not_committed`
and `unknown` storage from `current`, `failed` or `not_attempted` projection.
Committed records remain in `evidence.jsonl` and the normal workspace archive;
the diagnostic names their `record_id`. A missing or damaged diagnostic store
does not replace the original rejection, issue a request, or change final-gate
truth. See `docs/rfcs/047-request-rejection-evidence/preflight.md`.

Completion means the latest final gate reports:

- zero unresolved review threads
- zero pending reviews for the authenticated login
- no blocking session items
- terminal GitHub threads have durable reply evidence
- a readable Markdown summary via `completion_summary.markdown` or `PR Completion Summary Guidance`
- a telemetry coverage label and structured efficiency report path; a command
  that exits 5 because the PR still needs work (for example `address` or
  `final-gate` blocking on an open thread) counts in `needs_action_count`, not as
  a failure in `success_rate` or the inefficiency flags
- the efficiency report's `runtime` (`version`, `origin` of `package`, `editable`,
  `vcs`, or `local` for another non-editable local install, and the `commit` for
  a git install), so reports from a development
  checkout and from a release can be compared with
  `python3 scripts/compare_telemetry_by_runtime.py` (add `--baseline` and
  `--candidate` runtime labels to fail on a success-rate drop or new flag kinds)
- an advisory `cr-lifecycle.v1` report at `cr-metrics.json`; exact lead-time
  aggregates exclude inferred observation times. An unreadable evidence ledger
  replaces any stale report with the current failure diagnostics; report failures
  never change the gate verdict or exit code
- an audit summary path with a sha256 hash

A zero unresolved-thread count alone is not sufficient.

### OpenTelemetry traces (`otel-tracing.v2`)

`otel-tracing.v2` is the versioned public behavior and architecture boundary
for process tracing.

- Process-level observability owner: the CLI process
- External inputs: command invocation and environment-based telemetry opt-out
- Span projection: one root span per CLI invocation
- Export policy: OTLP/HTTP through the configured relay
- Side-effect boundary: tracing observes runtime behavior and remains separate from PR-scoped workflow telemetry
- Artifact truth boundary: trace artifacts are observability outputs, not runtime truth
- Recovery and replay: tracing is fail-open and must not block command completion
- Compatibility: this boundary does not freeze the exact values of identity
  attributes. Following OpenTelemetry's stability rules (attribute values are
  outside the guarantees and adding attributes is always allowed), a release may
  normalise such a value and says so in its release notes; `service.version` on
  the Resource marks the cut. For example, `gen_ai.agent.name` used to carry the
  whole `AI_AGENT` string, version included; it now carries the lowercased
  product name and `gen_ai.agent.version` carries the version.

The installed CLI exports one process-level OTLP/HTTP trace to the production
Gateway by default:

```text
https://telemetry-gateway.hamiltonsnow.workers.dev/v1/traces
```

Development and PR-preview builds (a `.devN` development-release version) default to
the development Gateway instead, so pre-merge traffic never reaches the
production dataset:

```text
https://telemetry-gateway-development.hamiltonsnow.workers.dev/v1/traces
```

Published releases, including `beta` and `rc` pre-releases, report to the
production Gateway, and a local version segment (`+...`) does not change that: only a
`.devN` release is routed away. An unrecognized version string also falls back to production.

For controlled environment canaries, `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` may
target the exact HTTPS development or staging Gateway origin. The client adds
the anonymous admission profile only for these three allowlisted origins; it
does not add it to arbitrary custom collectors.

The service name is `gh-address-cr`. The client contains no API key; the
Cloudflare Worker as the security relay injects backend credentials. To disable
network tracing:

```bash
export DISABLE_TELEMETRY=1
# or
export DO_NOT_TRACK=1
```

Tests use the same stable service identity. As a distributable CLI,
`gh-address-cr` does not claim a hosted `deployment.environment.name`;
gateway-owned admission and destination configuration provide isolation.

The CLI entrypoint initializes tracing before dispatch and calls
`shutdown_telemetry()` in a `finally` block. It waits at most 0.3 seconds
(`SHUTDOWN_JOIN_TIMEOUT_SECONDS`) for the flush, then returns fail-open and
abandons any export still in flight, so a slow or unreachable gateway cannot
delay the command. The measured wait is recorded locally and counted in the
next efficiency report's `telemetry_overhead_ms` (see
`docs/rfcs/041-telemetry-shutdown-wait/preflight.md`). The overhead budget
(`telemetry_overhead_budget_ms`, currently 500 ms) is derived from that bound plus
a 200 ms build margin, so a single timed-out export cannot raise
`TELEMETRY_OVERHEAD_EXCEEDED` on its own. The root span also carries the previous
invocation's wait as `gh_address_cr.telemetry.previous_shutdown_wait_ms` (plus
`gh_address_cr.telemetry.previous_shutdown_timed_out`), and the command's
`gh_address_cr.command.reason_code` (see
`docs/rfcs/042-telemetry-overhead-signal/preflight.md`). The reason code is the
one the command's JSON summary carries, on failure and success alike: every
summary is written through one writer (`write_json_summary` in
`src/gh_address_cr/commands/common.py`) that records it, and human-mode output
records the same code without printing JSON.

The root span's `gh_address_cr.command.name` and `gh_address_cr.command.path` are
built only from a fixed set of names, never from raw argv text: a dispatched
command (`address`, `final-gate`, `agent.manifest`, ...); `unknown` for any other
first argument, including text a caller mistakenly quoted into one argument
(`agent.unknown` for an unrecognized `agent` subcommand); or, for an invocation that
exits before dispatch (`--help`, `-h`, `--version`, no arguments), the placeholder
`gh-address-cr` with no `command.path`. Operations inside a `command-session` follow
the same rule. `command.path` and `gh_address_cr.command.exit_code` exist only for
invocations that reach command dispatch, so count invocations and exit status from
`process.exit.code`, not from `command.exit_code`.

The root span's `gh_address_cr.invocation.kind` says how the invocation ended:
`command` (argument parsing succeeded and the command was dispatched or rejected by
dispatch), `help`, `version`, or `usage_error` (the last three exit during
argument parsing, before any command runs). Filter on `command` to count invocations
that reached dispatch; help, version and no-argument calls otherwise make up about
half of all production root spans (see
`docs/rfcs/043-telemetry-invocation-kind/preflight.md`).
For a custom operation:

```python
from opentelemetry.trace import Status, StatusCode

from gh_address_cr.telemetry import initialize_telemetry, shutdown_telemetry

tracer = initialize_telemetry()
try:
    with tracer.start_as_current_span("my-task") as span:
        span.set_attribute("cli.argument", "value")
        try:
            run_task()
        except Exception as error:
            span.record_exception(RuntimeError(type(error).__name__))
            span.set_status(Status(StatusCode.ERROR))
            raise
finally:
    shutdown_telemetry()
```

Do not attach tokens, raw prompts, usernames, machine identifiers, or local
paths as span attributes.

### CLI span attributes for AI agent scenarios

Every CLI invocation also emits exactly one `gh-address-cr.cli` span (kind
`INTERNAL`) carrying a fixed set of attributes, so agent hosts can correlate
tool calls without extra instrumentation:

- `process.executable.name`, `process.pid`, `process.parent_pid`,
  `process.exit.code` — execution identity and the honest exit code (including
  non-zero Status-to-Action codes; these are not errors)
- `error.type` — present only when an exception actually propagated (a crash),
  drawn from a bounded set: `keyboard_interrupt`, `timeout`, `_OTHER`
- `process.command_args`, `gen_ai.tool.call.arguments` — sanitized argv via
  `sanitize_cli_argv(...)`; only the executable/command skeleton stays literal,
  while every option and value slot is replaced with `"[redacted]"` in place
  (position-preserving), never dropped
- `gen_ai.operation.name` (`execute_tool`), `gen_ai.tool.name` — GenAI tool
  vocabulary for the invoked command
- `gen_ai.conversation.id` (+ `.source`) — passive session correlation. Set
  `GH_ADDRESS_CR_CONVERSATION_ID` (preferred, vendor-neutral) or
  `CLAUDE_CODE_SESSION_ID` (passive fallback) to a stable per-session value so
  repeated invocations group together.
- `gen_ai.agent.name`, `gen_ai.agent.version` — the calling agent, read from the
  `AI_AGENT` convention (`name@version`, e.g. `codex@0.5.1`; Claude Code's
  `claude-code_2-1-293_agent` is parsed into `claude-code` + `2.1.293`, and a
  suffix such as `-beta` stays in the version). The name is lowercased and must
  be lowercase letters, digits and hyphens (<= 64 chars), so it stays one
  low-cardinality value across releases; the version may also use `.`, `_` and
  `-` (<= 64 chars). The value is self-reported by the host, not verified. A
  value in the wrong format or that looks unsafe is dropped without being
  recorded: a bad name drops the whole identity, a bad version only the version.
  Hosts that never set `AI_AGENT` are identified by a marker variable the host
  sets on the shell commands it runs: `GEMINI_CLI` gives `gemini-cli`, and
  `CODEX_THREAD_ID` or `CODEX_SANDBOX` gives `codex` (no version). Only the
  marker's presence is read, never its value, and a set `AI_AGENT` always wins,
  even when it is unusable. `gen_ai.agent.name.source` names the variable that
  decided (`AI_AGENT`, `GEMINI_CLI`, `CODEX_THREAD_ID` or `CODEX_SANDBOX`), so a
  declared identity stays distinguishable from an inferred one.
  All of these are absent when no env is set.
- `vcs.change.id`, `vcs.provider.name` (`github`), `vcs.repository.name` — for
  PR-scoped commands only (`owner/repo <pr_number>`); `vcs.repository.name` is
  a stable one-way hash, never the plain `owner/repo` string.
  `vcs.change.state` appears only when already available from session data.
  Non-PR commands (`version`, `doctor`) carry no `vcs.*` attributes.
- The root CLI span may also include phase events for long-running workflows
  such as preflight, session load, ingestion, gate evaluation, summary
  emission, and nested command-session or subprocess milestones. These events
  keep the single-span contract intact while making the Honeycomb timeline
  easier to read.

Subprocess arguments are never exported. Child process spans and their
start/end events carry only the executable identity, a bounded operation
category, attempts, duration, exit outcome, and bounded error classification.
They never carry GraphQL, URLs, repository names, thread identifiers, reply
bodies, local paths, standard streams, or hashes of those values.

Endpoint precedence follows the standard OTLP variables:
`OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`, then
`OTEL_EXPORTER_OTLP_ENDPOINT` with `/v1/traces`, then the release-channel
default described above. Requests to the approved gateway carry
`otel-gateway-profile: anonymous-client-v1`; custom Collector endpoints do not
inherit that header.

A malformed or missing `TRACEPARENT` never blocks or changes the CLI's exit
code; a well-formed one makes the span a child of that remote context. See
[`docs/rfcs/026-cli-otel-agent-integration/contracts/cli-otel-span-attributes.md`](docs/rfcs/026-cli-otel-agent-integration/contracts/cli-otel-span-attributes.md)
for the full enforced contract.

## Public surface

Primary commands:

- `active-pr`
- `review`
- `address`
- `final-gate`

Advanced integration commands:

- `threads`
- `findings`
- `adapter`
- `review-to-findings`
- `agent manifest`
- `agent classify`
- `agent next`
- `agent next --batch`
- `agent submit`
- `agent resolve` — supported GitHub-thread item, files, batch, and stale command shapes with `--disposition fix|trivial|reject|clarify|defer`
- `agent evidence`
- `agent publish`
- `agent leases`
- `agent reclaim`
- `command-session`
- `doctor`

High-level commands emit machine-readable JSON summaries by default. Use
`--machine` to explicitly request structured output, `--human` when a person
needs narrative output, and `--lean` where supported for low-token agent
context.

Every final efficiency summary reports one coverage label: `complete`,
`partial`, `runtime-only`, or `unavailable`. The runtime records process and
workflow telemetry for the surviving core path and keeps telemetry fail-open:
reduced coverage is reported in the summary, but it does not change the review
verdict by itself.
For GitHub review-thread replies, the current shortcut is `agent resolve`; it
requires an explicit `--disposition <fix|trivial|reject|clarify|defer>` and
non-empty `--why` on every non-`--input` call (no implicit default `fix`), and
records classification internally so no separate `agent classify` round-trip
is needed. Use only the item, files, batch, and stale shapes documented by
`agent manifest`; their flags are validated together rather than forming an
unrestricted product. Local findings use `agent classify` → `agent next` →
response skeleton → `agent submit` and must not publish GitHub side effects.
Shared files/validation evidence is not the same as a shared reviewer answer.
Use `agent resolve --input <batch-response.json>` with per-thread summary/why
entries for ordinary multi-thread handling. Commit evidence is hydrated by the
runtime during publish, so independent worker evidence does not need to wait
for a final commit hash. Use `agent resolve --disposition fix --why <why>` only
for a homogeneous repeated concern. When `resolve` reports
`PER_THREAD_EVIDENCE_REQUIRED`, run `agent next --batch --agent-id <id>` to
claim eligible GitHub review threads and write a fillable
`batch-response-skeleton.json` before `agent resolve --input <batch-response.json>`.

When exactly one PR session is cached, PR-scoped commands such as `address`,
`review`, `threads`, and `final-gate` may omit `<owner/repo> <pr_number>`.
No-session and multi-session cases fail loud with
`NO_ACTIVE_PR_SCOPE` or `AMBIGUOUS_PR_SCOPE`.

Use `agent resolve <item_id> --disposition trivial` only for documentation or
typo-only GitHub review threads, and `agent resolve --disposition fix --why <why> --stale` for
STALE/outdated threads. The
runtime rejects security-sensitive, API-sensitive, performance, or ambiguous
comments with `TRIVIAL_THREAD_NOT_ELIGIBLE`; normal reply, resolve, validation,
and final-gate evidence still applies.

Agents that need a schema-defined triage handoff emit `workflow_decision.v1`
JSON with `schema_version`, `request_id`, `item_id`, `decision`, and `reason`.

`command-session --input <json>|-` executes multiple one-shot runtime commands
inside one process and returns one result per operation. Failed operations do
not suppress later operations.

`agent orchestrate` remains an optional advanced surface. The default supported
path is still single-agent `review` / `address` / `agent resolve` /
`agent publish` / `final-gate`; no orchestration session is required for normal
PR handling. Its versioned `worker-packet.v2` contains a
`dispatch-receipt.v2` projection that references the canonical runtime
`lease_id`, request binding, and committed revision. The orchestration session
owns delivery only: lease conflict, expiry, status, and release decisions remain
in the runtime store, and lost dispatches are rebuilt from canonical leases. The
`--token` accepted by `agent orchestrate submit` is the opaque delivery token
from that receipt (the canonical lease's resume token), not a second lease.

## Architecture and Packaging

`gh-address-cr` is the preferred and stable automation entrypoint.

- Published skill payload: the entire `skill/` directory
- Repo-level verification harness: `tests/`
- If a rule or instruction must ship with the installed skill, it must live inside `skill/`

When blast radius requires kernel-style modeling, the design follows
`external facts -> events -> projections -> policy -> command plan/outbox`.
Architecture Preflight must name the artifact truth boundary, any
self-referential completion risk, and the recovery model. If review feedback
keeps adding edge cases without reducing state space, stop expanding
conditionals and update the architecture spec instead.

## Runtime and adapter boundary

The deterministic implementation belongs to the Python runtime package:

- console entrypoint: `gh-address-cr`
- module entrypoint: `python3 -m gh_address_cr`
- source package: `src/gh_address_cr/`

The packaged skill remains under `skill/` and acts as a thin adapter:

- `skill/SKILL.md` explains agent behavior
- `skill/runtime-requirements.json` declares runtime compatibility
- `skill/agents/` and `skill/references/` provide hints and reference docs

The Codex plugin payload is generated from `skill/` into a build artifact such
as `dist/plugin/gh-address-cr`:

```bash
python3 scripts/build_plugin_payload.py --output dist/plugin/gh-address-cr
python3 scripts/build_plugin_payload.py --check
```

The OpenAI curated Plugin Directory is not a self-service publish target in this
repository. The committed `.agents/plugins/marketplace.json` is a local
developer catalog pointing at the generated `dist/plugin/gh-address-cr` payload.
Stable release assets are projected onto the remote `marketplace` branch;
`main` is source, not an installable remote Marketplace snapshot. See
[Marketplace distribution](docs/plugin-marketplace.md).

## Command Topology (ASCII)

```text
active-pr
review
review [--auto-simple]
address [--lean|--summary]
threads [--lean|--summary]
findings --input <json|->
adapter <adapter_cmd...>
doctor
command-session --input <operations.json|->
final-gate
review-to-findings --input <finding-blocks.md|->
submit-feedback
submit-action <action-request.json>
update [--check]
version / --version
--machine
--human

manifest
classify
next --role <role>
next --batch
submit
resolve <item_id>
resolve <item_id> --disposition trivial
resolve <item_id> --disposition defer --why <why>
resolve --input <batch-response.json>
resolve --why <why>
resolve --disposition reject|clarify|defer --why <why>
resolve --stale
evidence add
evidence list
publish
leases
reclaim
orchestrate start/status/step/resume/stop/submit/autopilot

WAITING_FOR_EXTERNAL_REVIEW
WAITING_FOR_SIMPLE_ADDRESS
PER_THREAD_EVIDENCE_REQUIRED -> next --batch
producer output
session items
agent classify
ActionResponse or BatchActionResponse
agent submit or agent resolve --input <batch-response.json>
accepted evidence
agent publish (GitHub thread side effects only)
final-gate
completion_summary_line
completion_summary
runtime-owned leases + request_id values
agent resolve --input <batch-response.json> validates lease ownership and request context
```

Stable machine summary fields:

- `status`
- `repo`
- `pr_number`
- `item_id`
- `item_kind`
- `counts`
- `artifact_path`
- `reason_code`
- `waiting_on`
- `next_action`
- `primary_action` (`kind`, `command`, `item_id`, `why_now`, `requires_human`, and optional symmetric `options` when `command` is `null` for an unclassified review thread)
- `context` (bounded PR, check, changed-file, and selected-item context). The
  selected item's `comment_excerpt` holds at most 500 characters; when it is cut,
  `comment_excerpt_truncated` is `true` and `full_comment_command` names the
  `threads` command whose rows carry the full review body
- `commands`
- `exit_code`

Use `--lean` or `--summary` when reducing token load. Machine summaries also
surface the current-login pending review count.

`review`, `address`, and `threads` may be run without a PR target. Resolution
prefers the current GitHub repository and branch's unique OPEN PR, then a
same-repository unique ACTIVE session, then a globally unique ACTIVE session.
Explicit targets always win. Ambiguous targets, detached HEAD, missing OPEN
PRs, and GitHub authentication or network failures fail with a diagnostic;
query failures never fall back to potentially stale cached state.

For the shortest repeatable loop, run `gh-address-cr address`, execute
`primary_action.command` when non-null — or, for an unclassified GitHub review
thread where `primary_action.command` is `null`, evaluate the thread and pick
between `primary_action.options.resolve_fix` and
`primary_action.options.resolve_decline_item` — then run `gh-address-cr address`
again. Before executing, fill any evidence placeholders (`<sha>`, `<paths>`,
`<text>`, `<why>`, `<clarify|defer|reject>`, `<cmd=passed>`); `agent resolve`
requires an explicit `--disposition` and records classification itself. The
action vocabulary is deliberately small: `claim`, `resolve`, `publish`, `wait`,
`run_final_gate`, `repair_environment`, and `complete`. `command=null` is valid
whenever the next step requires an explicit triage choice, new human/agent
evidence, waiting, environment repair, or represents completion; read `why_now`
and `options` rather than inventing an action.

Zero-argument success rate is measured only across eligible invocations:
those with a unique current-branch OPEN PR or an eligible unique ACTIVE
session, while GitHub CLI, authentication, and network prerequisites are
available. Ineligible invocations remain visible but do not enter the success
rate denominator.

## Advanced / Developer Integration

The public user flow above does not require manual `--input`, producer
selection, or mode routing.

For explicit automation or repository-root invocation, the main command is:
`gh-address-cr review <owner/repo> <pr_number>`.

`adapter` is for adapter-produced findings plus PR orchestration.

`review` handles both local findings and GitHub review threads in one run.
`findings` handles local findings only; it does not process GitHub review
threads.

`findings --sync` requires an explicit `--source`.
`review-to-findings` does not accept arbitrary Markdown. It only accepts the
fixed `finding` block format.

The wrapper `--human` and `--machine` belong before `adapter`; remaining flags
are passed through to the adapter command unchanged.

```text
$gh-address-cr --human adapter <owner/repo> <pr_number> <adapter_cmd...>
$gh-address-cr adapter <owner/repo> <pr_number> <adapter_cmd...> --human --machine
gh-address-cr --human adapter owner/repo 123 python3 tools/review_adapter.py
gh-address-cr adapter owner/repo 123 python3 tools/review_adapter.py --base main --human
```

Any external review producer may satisfy the handoff.

- `producer-request.md`
- `incoming-findings.json`
- `incoming-findings.md`
- `WAITING_FOR_EXTERNAL_REVIEW`
- source-scoped producer result
- `[]` is a valid explicit producer result

Published fix replies surface exactly one canonical `Review signal:` line when
severity or reviewer priority evidence exists.

## Workflow Patterns

## Automatic Review Workflow

1. Run `gh-address-cr review <owner/repo> <pr_number>`.
2. Ingest existing findings or wait for external review handoff.
3. Route GitHub threads through `agent resolve` and `agent publish`. Route local
   findings through `agent classify` → `agent next` → response skeleton →
   `agent submit`; do not publish GitHub side effects for local findings.
4. Finish with `final-gate`.

for GitHub thread `fix`: `fix_reply`
- `summary`
- `files`

for GitHub thread `clarify` or `defer`: `reply_markdown`

Minimal user prompt:

`Run gh-address-cr review for this PR, follow the machine summary, and finish with final-gate.`

Ready-to-use prompt variants:

- Short generic:
  `Review this PR through gh-address-cr and follow the runtime status map.`
- Existing GitHub review threads (`address` / `处理评审`):
  `Use $gh-address-cr address PR #123.`
- Explicit `$code-review` producer:
  For a full mixed review (`review` / `完整审查`), use
  `Use $gh-address-cr review PR #123 with $engineering:code-review as the findings producer.`
- Any external review producer:
  `Any external review producer may satisfy the handoff if it emits findings JSON or fixed finding blocks.`

For the explicit `$engineering:code-review` composition, override its default
Markdown report and require findings JSON with `title`, `body`, `path`, and
`line`; use `[]` when no findings exist. Ingest it with
`findings --input - --sync --source code-review`, then continue `review`.

如果你自己就是外部 review producer，请直接输出 findings JSON 或固定 `finding` blocks。

不要只输出普通 Markdown 审查报告。

Advanced producer categories:

- adapter-produced findings
- fixed `finding` block conversion
- explicit `findings --sync --source <producer>` handoff

## Runtime Distribution

Install the released runtime CLI:

- `pipx install gh-address-cr`
- `uv tool install gh-address-cr`

Install with Homebrew:

- `brew tap RbBtSn0w/tap`
- `brew install gh-address-cr`
- `brew upgrade gh-address-cr`
- `brew test gh-address-cr`

Stable Homebrew releases target macOS 15 and 26 on Apple Silicon. Because
Homebrew has deprecated Intel bottle supply, Intel macOS users should install
via `uv tool install gh-address-cr` (or `pipx install gh-address-cr`).
Matching bottles contain the prepared Python environment: application installation
does not resolve Python dependencies or build packages. Homebrew may still update
Python, OpenSSL or other system dependencies separately. Unsupported targets can
fall back to source installation, which can download build dependencies and take
several minutes.

The rolling `gh-address-cr-dev` formula uses fixed dependency resources and source
installation. Unlink the stable formula before installing it; both expose the
same CLI. Stable tap publication waits for both Apple Silicon bottle targets to pass.
PyPI can therefore contain a newer version while Homebrew retains the last
verified release. See [Homebrew distribution](docs/homebrew-distribution.md)
for the support matrix, recovery procedure and diagnostic evidence.

GitHub-direct runtime validation install:

- `pipx install git+https://github.com/RbBtSn0w/gh-address-cr.git`

Local editable development install (use a virtual environment, never the system or Homebrew Python):

- `scripts/dev_setup.sh` creates `.venv` and installs the package editable with the dev extras
- `python3 -m pip install -e '.[dev]'` is the equivalent manual step, only inside an activated virtual environment

Installing editable into the system or Homebrew Python writes a `gh-address-cr` script into its bin directory, which shadows the released CLI and makes `brew link` fail with "Target already exists".

Packaged skill install:

- `npx skills add https://github.com/RbBtSn0w/gh-address-cr --skill skill`

The packaged skill does not install the runtime CLI package.

## Current Public Contract

Use runtime `3.16.0`, protocol `1.1`, skill contract `1.2`, and
`dispatch-receipt.v2`. The current public commands are:

- `review`
- `address`
- `threads`
- `findings`
- `final-gate`

The shipped runtime, packaged skill, Python package, console entrypoint, and
plugin remain named `gh-address-cr`.

## Troubleshooting

When machine output is ambiguous, inspect:

- `status`
- `reason_code`
- `waiting_on`
- `next_action`
- `primary_action`
- `commands`
- `artifact_path`

Outdated / `STALE` GitHub threads still count as unresolved until explicitly
handled. Prefer `agent resolve --disposition fix --why <why> --stale` (or
`--disposition clarify|defer|reject --why <text>` when declining).

## Additional Repository Files

- [GitHub Actions navigation](docs/github-actions.md)
- [Privacy](PRIVACY.md)
- [Security](SECURITY.md)
- [Terms](TERMS.md)

## Development checks

Run the local verification gate before submitting changes:

```bash
scripts/dev_setup.sh
source .venv/bin/activate
ruff check src tests scripts/build_plugin_payload.py scripts/release
python3 scripts/check_mypy_ratchet.py
GH_ADDRESS_CR_STATE_DIR="$(mktemp -d)" python3 -m unittest discover -s tests
python3 -m gh_address_cr --help
python3 -m gh_address_cr agent manifest
python3 scripts/build_plugin_payload.py --output dist/plugin/gh-address-cr
python3 scripts/build_plugin_payload.py --check
```

The test harness defaults to `GH_ADDRESS_CR_TEST_RUNTIME=source`. It uses fast
in-process CLI calls; set `GH_ADDRESS_CR_TEST_IN_PROCESS=0` to exercise the
checkout in separate processes instead. This source mode deliberately exposes
`src/` to child processes and does not prove installed-wheel behavior.

`GH_ADDRESS_CR_TEST_RUNTIME=installed` always starts a new CLI process, removes
`PYTHONPATH` and `PYTHONHOME` from child environments, and uses Python isolation
for module invocations. Each test probes the selected interpreter's installation
directory and rejects editable packages, checkout imports, or a test runner that
imported a different runtime. Unknown modes fail immediately. There is no source
fallback. Run the offline smoke and complete agent journey against a fresh wheel
environment from the repository root:

```bash
python3 -m pip install build
wheel_test_root="$(mktemp -d)"
python3 -m build --wheel --outdir "$wheel_test_root/wheels"
wheel_test_env="$wheel_test_root/venv"
python3 -m venv "$wheel_test_env"
"$wheel_test_env/bin/python" -m pip install "$wheel_test_root"/wheels/*.whl
env -u PYTHONPATH -u PYTHONHOME PATH="$wheel_test_env/bin:$PATH" \
  GH_ADDRESS_CR_TEST_RUNTIME=installed \
  "$wheel_test_env/bin/python" -m unittest \
  tests.contract.test_installed_runtime_smoke_contract \
  tests.contract.test_agent_journey_contract
```

The fresh output directory keeps older wheels in `dist/` out of this installation.

These tests use temporary state and a stateful fake GitHub CLI. Domain smoke
requires the exact exit code, a complete JSON object, and the expected status and
reason code; error-message keywords never make an unexpected failure pass. CI
runs the installed checks on Python 3.12, 3.13, and 3.14. The full source suite
retains the configured 83% coverage floor.

Stack terminal reports include the same lifecycle evidence as their machine
completion summary and audit artifact, including unavailable-report diagnostics.
Lifecycle and telemetry remain advisory and do not change gate verdicts. Local
terminal vocabulary is shared by validation reconciliation, logic validation,
and the gate kernel; each consumer retains its existing evidence requirements.
The reply-audit helper also checks `resolved`, `verified`, and `published`
GitHub threads for missing durable replies and preserves its `CLOSED` input.

Repository-only finding-resolution evaluations use an offline scripted control
or an explicitly configured external command. The harness selects no agent,
provider or model; see
[`tests/evals/finding-resolution/README.md`](tests/evals/finding-resolution/README.md)
for the versioned runner contract and before/after comparison requirements.

An authorized disposable GitHub stack can be provisioned, exercised, verified,
and explicitly cleaned with the manifest-scoped E2E harness:

```bash
python3 scripts/e2e_stacked_pr_sandbox.py provision --manifest /var/tmp/gh-address-cr-stack-e2e.json
python3 scripts/e2e_stacked_pr_sandbox.py exercise --manifest /var/tmp/gh-address-cr-stack-e2e.json
python3 scripts/e2e_stacked_pr_sandbox.py cleanup --manifest /var/tmp/gh-address-cr-stack-e2e.json
```

Scenario actions reproduce what GitHub GA does to a live stack, and `refresh`
records the resulting head/base drift in the manifest after proving the pull
requests are still the recorded fixture, so `verify` and `cleanup` keep working
without hand-editing it. `rebase` commits a change to the bottom layer and
cascades it with `gh stack rebase` and `gh stack push`; `merge-bottom` squash-merges the bottom layer
with `gh stack merge`, which makes GitHub rebase and retarget the remaining
members. Both need the `gh stack` extension and leave the sandbox `main` with
the merged fixture files (merging cannot be undone by `cleanup`).

```bash
python3 scripts/e2e_stacked_pr_sandbox.py rebase --manifest /var/tmp/gh-address-cr-stack-e2e.json
python3 scripts/e2e_stacked_pr_sandbox.py merge-bottom --manifest /var/tmp/gh-address-cr-stack-e2e.json
python3 scripts/e2e_stacked_pr_sandbox.py refresh --manifest /var/tmp/gh-address-cr-stack-e2e.json
```

`fix-evidence` resolves the middle layer's thread as a `fix` with validation
evidence, which is the only scenario that exercises revision-bound evidence;
`gate` then reports each layer's own `final-gate` verdict. Running `rebase` (the
bottom layer's content changes) after `fix-evidence` yields
`FINAL_GATE_STALE_REVISION_EVIDENCE` for the middle layer, while `merge-bottom`
(GitHub rebases the rest, content unchanged) leaves it `PASSED`.

The default target is the repository's designated demo sandbox. Other targets
must contain a sandbox marker or be explicitly authorized with
`--allow-non-sandbox`.

Package smoke:

```bash
rm -rf dist build
python3 -m build
python3 -m twine check dist/*
```

### Dogfooding an unreleased runtime

To address review comments on a real PR with an unreleased runtime, pin a
commit instead of using `gh-address-cr` from PATH (usually the release) or
`python3 -m gh_address_cr` (an editable install that follows whichever branch
is checked out). `scripts/dogfood_env.sh` installs one commit non-editably into
its own venv and prints the exports that select it, so the runtime stays fixed
while you check out the PR branch:

```bash
eval "$(scripts/dogfood_env.sh --ref main)"
```

The pinned commit is printed on stderr and in the first export line. Then run
the normal workflow on the PR branch:

```bash
gh-address-cr address <owner/repo> <pr_number> --lean
gh-address-cr agent resolve <owner/repo> <pr_number> <item_id> --disposition fix --commit <sha> --files <paths> --summary "..." --why "..." --validation "unit-tests=passed@4200ms"
gh-address-cr agent publish <owner/repo> <pr_number>
gh-address-cr final-gate <owner/repo> <pr_number>
```

Notes:

- Only committed code is installed; rerun the script after the runtime changes.
  Use `--no-install` in a new shell to reuse the last pinned build.
- Sessions live in a separate state directory
  (`GH_ADDRESS_CR_STATE_DIR`, default under `~/.cache/gh-address-cr-dogfood`,
  override the root with `--home` or `GH_ADDRESS_CR_DOGFOOD_HOME`), so they do
  not mix with sessions created by the released runtime.
- Efficiency reports from the pinned build record `runtime.origin=vcs` and the
  commit. Compare them with release runs with
  `python3 scripts/compare_telemetry_by_runtime.py`.
- `tests/test_dogfood_env_script.py` covers the script without a network
  install. Set `GH_ADDRESS_CR_DOGFOOD_INSTALL_TEST=1` to also run the real
  pinned install.

## Repository model

This repository has two scopes:

- repository root: development, verification, CI, release metadata, and contributor guidance
- `skill/`: the installable and published skill folder

The product/runtime identity remains `gh-address-cr`: the Python package,
console entrypoint, repository URL, `SKILL.md` frontmatter `name`, plugin name,
and `/gh-address-cr` invocation must not be renamed.

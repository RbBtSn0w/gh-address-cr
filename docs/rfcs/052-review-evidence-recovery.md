# Review page completeness and reply recovery

The GitHub client admits live thread and comment pages only after checking the
node list, pagination metadata and forward cursor progress. A malformed page
raises GITHUB_INCOMPLETE_RESPONSE before a partial snapshot reaches the gate.
A complete empty page remains a valid observation.

SQLite owns each reply command and its attempt evidence. The publisher
includes an opaque, attempt-specific marker in the Markdown sent to GitHub. Recovery checks the authenticated viewer, concrete
comment URL and digest of the sent body including the marker. A previous comment on
the same thread, even with identical visible text, cannot identify a new plan.

| Durable fact | Remote evidence | Action |
| --- | --- | --- |
| Live owner | Any | Wait |
| Successful reply with URL | Recorded | Reuse URL |
| Lost executor or unsuccessful reply call | Matching latest viewer reply | Record success and continue to resolve |
| Interrupted attempt | Complete history proves no viewer reply | Record no effect and retry under the execution lock |
| Unconfirmed reply call | No matching visible reply | Keep the item open for reconciliation |
| Ambiguous or incomplete history | Any other observation | Require item-scoped reconciliation |

Explicit pre-execution failures can retry after a confirmed no-effect result.
A thread refresh may cache any viewer URL. During recovery only an explicit
manual reconciliation event after the last reply attempt can substitute for
the remote marker match. This lookup reads canonical SQLite evidence.
Old failed replies carry no proof that the write was rejected. They follow the
same reconciliation rule as an unconfirmed call. Historical unmarked replies can
be supplied through the existing evidence command. An idempotent resolve keeps
its own retry policy.

The SQLite transition and reply evidence commit together. JSON projections and
OTel remain diagnostic outputs. Existing outbox and GitHub call telemetry
cover the boundary without recording comment text, URLs or markers.
Contract tests exercise invalid and empty pages, repeated cursors, a lost
acknowledgement across invocations, a prior attributed reply, and normal crash
recovery. Git path selection separately uses NUL-delimited names from both
Git commands and is verified against a temporary repository.

### Reviewed failure boundaries

The first comments connection follows the same validation as continuation pages.
A reply with incomplete author or URL evidence cannot prove absence. A deleted
author may still allow positive evidence from another identifiable reply.

Before a POST, the executor derives an opaque marker from the command key and
the nonce acquired with the attempt lock. It records the SHA-256 of the actual
marked body (excluding trailing line endings) on the in-flight attempt evidence
in the same SQLite transaction as the outbox transition. Recovery reads the
last in-flight attempt for that item and key. It compares the remote text with
that digest without reading local HEAD. Attempts predating this field still
support manual reconciliation. An authorized fresh send renders and validates
its own body before dispatch. These additive attempt fields require no schema
migration or secondary store.

A typed subprocess result distinguishes failure to spawn from an I/O failure
after spawn. GitHub translates the former into a pre-dispatch error. The failed
attempt and its no-effect classification commit together. The GitHub error
diagnostic, measured subprocess exit and existing persistence spans remain
observable. Tests cover the default runner with both forms of exit 127, changed
checkout after response loss, and incomplete initial comment evidence.

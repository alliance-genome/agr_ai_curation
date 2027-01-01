# Shared validation review engine

The unreleased validation-review integration branch contains the shared engine
(ALL-1442), chat adapter (ALL-1443), and configured flow/batch adapter with targeted
extractor follow-up (ALL-1444). ALL-1445 owns the curator UI integration. Production
activation requires representative calibration and cost-policy approval in ALL-1446.

## Runtime contract

1. Authenticate the owner/document/session. Construct `HistoryScope` and immutable
   extraction history before any validator call. Declare all episode obligations,
   including inactive, unavailable and missing-input bindings.
2. Create durable scopes with `admission.create_scope`: optional batch/workspace
   parent, document operation, then attach each artifact episode. Server-owned
   operation IDs/cardinalities survive reconnect and worker restarts. A human
   renewal names its predecessor, authenticated owner and reason; it retains the
   parent allowances. It does not refill them.
3. Freeze requests and exact saved validator receipts through `scheduling.initial`.
   Attempt creation, admission reservation and work scheduling commit together:
   every initial work item of an episode is queued in one transaction, or none is.
   Do not substitute package defaults for saved custom validator revisions.
4. Run `execution.execute` with a trusted validator adapter. The adapter must
   reauthorize the receipt, retain supplied-context-only validator tools, use the
   measured model boundary, and return one `ValidatorOutcome` per named attempt.
   Shared executions still retain separate logical target attempts. Reconsideration
   payloads carry original requests, parent decisions, prior answers/uncertainty,
   exact evidence bodies/references and the locked reconsideration protocol.
5. Construct the reusable `validation_reviewer` with `reviewer.create_reviewer`
   and run it through `reviewer.run`, or bind the same tools and execution budget
   to an actual named runtime supervisor. Supply authenticated reading tools and
   a checkpoint loader; model arguments never choose ownership, episode, actor,
   validator revision or envelope/source linkage. Apply the tool surface inside
   the budget scope, including nested agents.
6. Decisions publish the current envelope, selected-value ledger and curator
   authority changes in one transaction. The checkpoint may start at revision 0
   with valid durable source/session linkage. `expected_version` means the target
   head CAS version, not `selection_generation`. Conflicts roll back the whole group.
   Replaying identical decision operations returns the saved response without a
   new publication. Each `selected_projection` fact pins an immutable `delta/v1`
   checkpoint of the envelope, manifest and revision. The first publication stores
   the base. Later publications store changes against the preceding publication
   under the artifact lock. Exact reads follow the pinned hashes back to the base
   and verify the reconstructed payload. Pre-v0.13 inline facts can be read
   directly and can serve as the base for the next publication.
   A completed episode does not expire retroactively.
7. For a dependent wave, `waves.advance` waits for explicit review of selected
   prerequisites, then invokes a trusted, pure input-selector callback under the
   structural transaction. The builder must use declared structural selectors,
   not a semantic quality test. It receives exact selected answers; returned
   requests must contain a dictionary `request.selected_inputs`, with all
   prerequisite-derived selector values in that mapping. Other request fields
   retain original extraction/evidence only. Requests get pinned prerequisite
   versions and the same episode; malformed shapes are rejected before dispatch. No extraction
   is rerun. Return no requests for structurally missing required inputs. A baseline
   or curator prerequisite returns an explicit `non_validator_prerequisite`
   not-runnable outcome until an actor adapter supports that source.
8. After a prerequisite changes, explicitly request reconsideration of a previously
   attempted dependent. Supply a trusted `refresh_inputs(original_request, sources)`
   callback to `scheduling.reconsider` (or the bound tool/reviewer factory). This
   pure callback applies the binding's declared selectors and returns only the new
   `selected_inputs`; return `None` when required inputs are unavailable. The engine
   freezes current explicitly reviewed prerequisite pins, a fresh outer attempt identity, the
   unchanged extraction/evidence/result anchors and the saved validator receipt.
   The retry consumes the same target/run/batch allowances. Changed target lineage
   is never refreshed this way. Replaying an operation returns its original work
   before invoking the builder or inspecting changed selections.

Tool input and compare-and-set conflicts return structured, atomically unapplied
results for the reviewer to correct. Per-target retry limits do not stop unrelated
review decisions. Episode-wide deadline, tool and turn stops still stop the run. The supervisor's final prose cannot override ledger readiness.
A source a save builds or publishes that fails envelope validation is a system
error, not a conflict: it stops the run with `source_projection_invalid` at the
first failure, with an ERROR log and one operational-failure report (see Source
envelope integrity in `VALIDATION_HISTORY.md`).

## Unknown completion and recovery

Claims are fenced by durable leases. The executor renews its lease while a validator
callback runs; renewal never extends the episode deadline. Lost ownership or an
explicit episode stop cancels the callback. Recovery never blindly resends submitted
work. Unsubmitted expired claims may be delivered
again. Once submission starts, a disconnected worker is uncertain: do not replay
its provider call. Keep the reservation. Recovery/uncertainty facts remain in the
immutable ledger, and late results are retained without granting selection rights.
An acknowledgement can name the exact uncertain attempt without inventing a
completion. A later real answer still requires its own explicit review. If that
answer arrives after a retry completed the episode, the next authorized ledger
operation structurally reopens the same episode and records why. It retains the
accepted retry, original deadline and all charges. Expired, cancelled, superseded
and retired episodes cannot publish late selections; no new allowance is granted.

Expiry cancels awaited work through the deadline timeout and prevents new work or
selection publication. Hosts call `admission.cancel` with the authenticated owner and reason, and cancel
their running reviewer task. Batch/workspace hosts also stop admitting new child
operations. They must not delete scopes/jobs. A known pre-generation admission
refusal records its exact stop reason/resource as an operational failed completion,
not an unknown scientific answer. Once any provider call is admitted, ambiguous
stops retain reservations and unknown outcomes. Scientific disagreement, unresolved answers,
exhaustion and operational uncertainty are distinct from acceptance.

## Context capacity and actual usage

Ordinary review work does not have a cumulative token completion ceiling and does
not reserve a model's hypothetical maximum output. The shared context-capacity
path checks actual request fit, preserves full archived source history, and uses
native or standalone OpenAI compaction as needed. The compaction threshold is a
context-management trigger, not a maximum request size or lifetime token budget.
Provider output settings are unchanged by review accounting.

Each outgoing provider operation is registered durably, then its reported input
and output tokens are aggregated once across its episode and parent scopes.
Native Responses usage and standalone compaction both pass through measurement.
Usage without a terminal report stays explicitly uncertain; it is not reported as
zero cost. Status exposes reported tokens, pending calls and uncertain calls
separately from remaining structural quotas. Compaction never resets usage,
semantic attempts, deadlines or scientific history. Provider usage is not itself
a dollar amount; any explicit operator spending policy is separate.

The pinned WebSocket adapter does not replay a frame after sending begins. HTTP
clients must have internal retries disabled; SDK retries are separately measured.
Only the named reviewer consumes reviewer-turn allowances. Standalone compaction
does not consume a semantic attempt or reviewer turn, but retains review ownership,
cancellation and the fixed deadline. Unsupported direct request shapes remain
explicit errors. No transport downgrade is introduced.

Migration e3f7a9b1c2d4 requires drained review workers. It archives complete original
scope/episode rows in an immutable transition table before retiring only token
policy/allowance fields. Existing charges, reservations, coverage facts, attempt
counts, deadlines and scientific history remain intact. It neither resumes
uncertain work nor grants another round. Existing old provider reservations can
still reconcile their actual usage. Historical token coverage credits are retained
as evidence and no longer interpreted as quotas.

## Limits and exact reads

Structural settings remain documented in `.env.example` and forwarded to backend,
benchmark worker and tests: 2 attempts/target and 2 extraction attempts per entry.
The former shared extra-attempt ceilings (`VALIDATION_REVIEW_EXTRA_PER_RUN` and
`VALIDATION_REVIEW_EXTRA_PER_BATCH`) are retired in favor of the unified per-paper
safety budget (`PAPER_RUN_MAX_WALL_SECONDS`, `PAPER_RUN_MAX_COST_USD`). Reviewer
model calls, tools and whole-review deadlines are uncapped by default: leave
`VALIDATION_REVIEW_REVIEWER_TURNS`, `VALIDATION_REVIEW_REVIEWER_TOOLS` and
`VALIDATION_REVIEW_DEADLINE_SECONDS` blank.
Positive values opt into operator caps. Existing frozen integer policies retain
those caps and their consumed allowance; changing defaults does not refill them. Structural quota warnings remain at 75%/90%. The former
reviewer/initial/reconsideration token ceiling settings are retired. Explicit
curator renewal preserves previous history. Extractor/formatter limits are unchanged.

Protocol transport defaults are 8000 reason/instruction characters and 64KiB
serialized history pages; per-call decision-entry and evidence-reference counts
are uncapped (retired alongside the shared extra-attempt ceilings in favor of
the per-paper wall-clock and USD safety budget). Oversized inputs are rejected,
not truncated. Grouped review and escaped/non-ASCII multi-page fixtures exercise
these contracts. The delivery lease defaults to 60 seconds.

Packets pin original extraction, complete fact references, decisions, prerequisites
and budget snapshots. `read_validation_history` returns canonical ASCII JSON byte
ranges. Concatenate the pages using their continuation offsets. For selected
projections, the page SHA identifies the listed fact and every continuation uses
that SHA. The pages contain the approved envelope, complete manifest and revision.
The reader verifies the fact before following its checkpoint and verifies the
reconstructed content against the checkpoint's payload SHA.
`fact_id=baseline` reads the bound artifact's immutable original. Paging has no
separate total-data cap and never truncates the stored body. General reviewer tool allowances and the fixed deadline still apply during an
active review; provider usage is metered without a cumulative token ceiling.

Manifest units expose their decision-unit metadata before selection. A null
`decision_unit` or empty configured `decision_units` means whole-target review:
use the frozen attempt's `input.target_id` for both `target_id` and
`decision_unit_id`. For component bindings, keep the binding parent as `target_id`
and select the child `decision_unit_id` from the attempt's `coverage`. The manifest
unit's `target_id` identifies that unit and its `version` supplies `expected_version`.
`logical_attempt_id` is the attempt reference's fact ID, not the completion's ID.
These identifiers route an explicit scientific decision; they never choose its action.
Pending
answer blockers carry exact `attempt_ref` and `completion_ref` fact IDs/SHAs;
unfinished execution carries only `attempt_ref`. These references follow the
existing episode/retained-review coverage and do not choose an answer or change
readiness. They let the supervisor navigate directly to the request and answer
without joining the full audit index itself. Previously pinned packets remain
immutable; a new packet reflects the current state and these reference fields.

`get_validation_record_source(target_id)` pins one original normalized record and
its attached supporting evidence. Object, nested field/element and binding targets
resolve to the same object source reference; they cannot select another owner or
artifact. Read the returned fact through `read_validation_history`, including all
continuation pages. The view records the baseline SHA, object-target SHA, source
document, provenance digest and explicit historical/original-availability status.
It is not a current selected value, validator answer or reconstructed typed source.
Later contributions without a baseline original must be inspected through their
exact contribution facts. Retired original records remain readable for audit.

`get_validation_record_sources(target_ids)` returns related records inline and sends
each shared evidence record once, so the supervisor can assess a group in one model
turn and save its decisions in one `record_validation_review` call. Every record
keeps its own explicit decision and reason. Each returned record names the same exact
fact as the single-record tool. Scientific values are complete; repeated bookkeeping
and fragment text already in the verified quote are left out of the inline view only.
A response stays within `VALIDATION_REVIEW_PACKET_BYTES` and returns at most
`VALIDATION_REVIEW_SOURCE_GROUP_RECORDS` records; the remainder are named for another
call and nothing is truncated. Outstanding rows carry `evidence_group`, a key for the
evidence a record cites, and are ordered by it.

### Compact review packet

`read_review_packet()` is the first-pass read. It pins every outstanding record of
the bound episode in one immutable `review_decision_packet` fact and returns it in
whole-record pages of at most `VALIDATION_REVIEW_PACKET_BYTES`; pass the returned
`packet_id` and `next_page` to read the rest of the same packet. The same live state
pins the same packet, and any decision, answer or source change pins a new one.

Each record shows its original extracted values in full, the evidence it cites as `E`
handles, references to other records in the packet as `R` handles, its `target_id`
for follow-up tools, and its review items. Each quote appears once under `evidence`
with its place in the paper. Copies of a quote share an entry only when their place
agrees and their citation fields (entity, agent note, supported field paths) are
equal; any other copy keeps its own fields and points at the first entry with
`same_quote_as` instead of repeating the quote. The review items are:

- `record`: the extracted record itself, for extraction-only review.
- `validator_answer`: the validator, field, values sent (evidence cited by handle),
  status, resolved values, explanation, curator message, questions, issues, missing
  fields, per-component decisions and the scalar fields of resolved objects. An
  unresolved answer keeps every candidate it considered, with each candidate's own
  assessment. Fields a validator's own result schema adds, such as a policy decision
  or its violations, are shown under `additional_fields`. When a validator result
  schema declares a `ValidatorPacketContract` (`__packet_contract__`), compact
  packets trim resolved extra candidate lists (and resolved component candidate
  lists) to the chosen candidate(s) plus a `<field>_other_count` when other
  candidates were omitted, drop duplicate extra candidate lists on unresolved
  answers when the compact top-level `candidates` list already covers them
  (lifting any declared compact label/detail cues onto top-level `candidates`),
  and strip raw `source_record` payloads from component-level candidates while
  preserving each candidate's assessment and non-`source_record` detail fields.
  When a saved `candidate` recipe records a `result_schema` descriptor, the packet
  verifies its schema digest before applying that schema's contract; completions
  without a verified saved descriptor preserve full extra fields. A dependent
  answer's `prerequisites` lists each selection it used and the answer or source that
  selection chose, as exact references for `read_validation_history`. An item decided
  before shows `earlier_decision` (`earlier_decisions` per component). Complete
  candidate lists, raw provider source records, lookup logs and request bookkeeping
  stay untouched in exact history.
- `optional_input_absent` and `lookup_not_supported`: the declared absence or the
  configured refusal, with the values and evidence the binding would have sent.
- `uncertain_outcome`: a validation that stopped without an answer and has a recorded
  operational uncertainty, for example after a worker crash. Its handle accepts only
  `acknowledge_failure`, which clears the blocker without a scientific verdict.
- `waiting`: work that cannot be decided now (a field whose newest validation is
  still running, even if an older answer exists; a curator-owned record; an answer
  the reviewer rejected or deferred in this round with nothing new since). It has no
  handle, so a save can never select an answer the reviewer did not read or one a
  running validation may replace. An answer the reviewer already decided returns as
  a `validator_answer` with a handle once something new arrives for its record (a
  follow-up request, a contribution, a source input or another answer) or a later
  round begins. The newest completed answer whose inputs are still current is the one
  offered. The packet and continuation use one test for this, `continuation.decidable`.

Every decidable item carries a `D` handle, or one handle per covered component. The
pinned fact maps each handle to its target, decision unit, attempt or extraction or
applicability reference, and the unit version at the time the packet was read.
`record_validation_review(operation_id, packet_id, packet_decisions)` takes `handle`,
`action`, `reason` and, where allowed, `absence_assessment`, `unresolved_fields` or,
for `retire`, `evidence` (`E` handles from the same packet).
The server expands each handle into the same exact entry the explicit form uses, so
decision facts keep their existing shape, and the pinned version makes any change
since the read a stale-version conflict. Two handles for one record field in a call
are refused, naming both. A conflict that names a record uses its handle; the response
lists each applied handle with its `decision_unit_id` and binding `target_id`. A
record too large for one page is listed under `too_large` with its target and handles
for the exact-history tools. The explicit `entries` form is unchanged and has no
`retire` action.

`reject` records an opinion and does not remove an original extraction-only record:
its selection stays empty and it remains an `unreviewed` blocker. `retire` on any
handle of a record removes the whole record, with its validator bindings, from current
results (see Retirement by the reviewer in `VALIDATION_HISTORY.md`); a save with any
`retire` runs through the bound source boundary, so retirements and the other
decisions publish atomically, and the result names each retired handle with its
`retirement_id` plus the new `source_state_sha256`, and any `affected_bindings` with
their `selection_id`. When a save leaves review not ready, its result carries
`blocking`: the round's manifest blockers grouped by code, each with the handles (or
target IDs for units outside the packet) and a plain `clears_with` step derived from
the code and the unit's review mode. Curator saves do not get this list;
`get_validation_review_status` returns the same list, by target ID, when not ready.
In a curator-requested round the reviewer cannot retire the records the curator asked
to re-review (`review_target_ids`), directly or through `decide_record_retirement`; it accepts them or leaves them pending with a
reason, and the curator decides. A save can retire records from one packet only once,
since a retirement changes the packet's source digest.

Protocol v6 asks the supervisor to read the packet once, decide every handle with a
reason specific to each record, save in one call, and send one targeted follow-up covering all
deferred records. It states the outcomes (each record ends accepted, retired or left
pending), that a record must be shown in the paper to answer the question, that
reject does not remove a record, that each record gets one targeted follow-up per
review round with a fresh one per curator-requested round, and that a follow-up finding
nothing new about a field is not a finding about the record's scope. Curator-requested rounds, follow-up
contribution selection and extractor-recommended retirement keep the exact-history
tools.

### Review progress lines

While review runs, each review tool adds one plain-language progress line to a live
curator stream (`reviewPhase: supervisor_review`), for example "Supervisor review:
reviewing 8 records and 24 validation results" or "Supervisor review: saving 32
decisions". Calls of the same tool that overlap, such as a parallel burst of history
reads, share one line. Runs without a live stream emit nothing.

Each review carries the instructions its own extractor ran under, taken from the
extraction's saved provenance, so scope is judged against the actual criteria. They
sit in the phase instructions, which every request resends and compaction leaves
alone. One review covers one extraction, so it never holds another agent's rules.
Follow-up results keep the extractor's name, receipt and `contract_sha256`, not a
copy of its setup.

Supervisor review runs on `VALIDATION_REVIEW_MODEL` with
`VALIDATION_REVIEW_REASONING`, separately from the supervisor that routes curator
requests. An empty model keeps the supervisor's own model, and benchmark runs keep
their pinned route.

### Decisions quick check (`strict_skip` default and `shadow` mode)

`VALIDATION_REVIEW_QUICK_CHECK_MODE` supports `strict_skip` (default), `shadow`, and
`off` (`src/lib/validation_review/quick_check.py`), and
`VALIDATION_REVIEW_QUICK_CHECK_PROVIDER` selects `openai` (`gpt-6-luna`, default) or
`gemini` (`gemini-decision-2` via direct Google REST in `decisions_transport.py`).
Both active and shadow modes send the review packet to the configured Decisions API
with records in forward and reversed order because order shifts the answers, and
average the two orders. Packets that fit within `VALIDATION_REVIEW_QUICK_CHECK_MAX_REQUEST_CHARS`
and `MAX_QUESTIONS_PER_REQUEST` (`400`) run as one batch of two concurrent calls
(`forward` and `reversed`), byte-identical to the single-request format. Larger packets
are partitioned into contiguous record-group batches (keeping leading sub-records
attached to their owning top-level record) and executed sequentially with two
concurrent order calls per batch; if an indivisible record group still exceeds the
request cap, the check fails open before dispatching any provider call. Each top-level record gets the
questions of definition
`v6-shadow`: within the request (lenient wording), an identity value missing from or
contradicted by its quotes, not part of this study's own work, what should happen to
it (accept, remove as out of scope, needs review), and for each resolved validator
answer, same entity and species. Code turns the negated questions around (1 - p) and
applies three rules to name a candidate route per record:

- removal only: remove a top-level object record whose averaged scope is below 0.5.
  The 0.5 comes from the trial's averaged-scope analysis (`order_avg_test`,
  "avg remove<0.5"), not from its forward-only `A_remove_only` rule, which used 0.3;
- balanced: remove below 0.3; skip the supervisor when scope is at least 0.8,
  1 - missing-identity at least 0.8, 1 - not-own-study at least 0.9 and every
  validator answer at least 0.8;
- strict: balanced, and the accept choice at least 0.5 to skip.

Records with one of the platform's reference roles (`metadata_only`,
`supporting_reference`, `validated_reference`) are sub-records and always route
to the supervisor. As in the trial, they are rendered in the input and numbered
with the other records, but they are never asked about. Every other role is
top-level. A record whose values are an evidence handle (an evidence-quote record,
whose whole payload is one saved evidence record) is rendered as one `value` line,
as the trial did. A record with an answer missing
or refused in either order is never skipped, and an object record without a scope
answer is never removed; both are logged with the reason `unanswered`. If any order
or batch fails, subsequent batches are skipped, the check is logged as failed (retaining
completed requests' usage and earlier completed answers/diagnostics), and no record
gets an average, a skip, or a removal.

Deliberate differences from the trial's rules (`final_rules.py`):

- sub-records are rendered but never asked about, and never skip (the trial asked
  about every record in a group and let any role skip);
- claim records are never removed (the trial could remove them);
- every resolved validator answer must be answered to skip (the trial ignored an
  absent validator score);
- every score is the average of the two record orders (the trial's skip rules used
  forward-order scores).

In `strict_skip` mode (the default), `quick_check.apply_strict_skip` runs
synchronously in `ChatReview.review_result` (covering Chat, Flow, and Batch) right
after initial validation and dependent-wave advancement, before the supervisor
reviewer phase is created. It pins the packet with `reads.pin_review_packet` (without
recording a reviewer read, and skipping non-open, already-ready, handle-less, or
curator-requested workspace rounds where `review_target_ids is not None`).
`strict_skip` is strictly skip-only (it NEVER auto-removes records): only top-level
records routed to `strict == "skip"` whose `review` items are non-empty and all pass
structural eligibility guards (single-handle `record` or completed `validator_answer`
items without `earlier_decision` / `earlier_decisions`, `outcome`, or unanswered
validator state) are auto-accepted via `decisions.record_packet_decisions` under the
auditable actor `validation_review.quick_check:<model>` (for example
`validation_review.quick_check:gpt-6-luna` or
`validation_review.quick_check:gemini-decision-2`) with an empty reason
(`reason=None` normalized to `""`, which projects as `object.review_reason = None`).
After committing, `adapter.advance(checkpoint)` runs to handle any `runs_after` wave-2
validators unlocked by those accepts. If `admission.status` reports `ready=True`,
review completes immediately with `0` supervisor reviewer turns; otherwise supervisor
review runs on whatever undecided records remain. Cancellation, paper-run budget
exhaustion, and expected review stops (including episode deadline expiry) propagate;
any other pre-commit quick-check failure reports to Sentry, emits a failed
`review_quick_check.strict_skip` trace event, and fails open to the full supervisor
review. Once auto-accepts commit, post-commit errors (such as wave-2 advancement
stops or status-read failures) propagate through the normal review-stop handler with
those committed accepts retained rather than being swallowed as fail-open. Clean `accept` decisions from the supervisor reviewer may also
omit `reason` (`null`) unless noting a caveat or applicability assessment; non-trivial
decisions (`retire`, `reject`, `defer`, `acknowledge_failure`, `revoke`, and
applicability `accept`) still require a concise, record-specific biologist reason.

In `shadow` mode, the check starts asynchronously when `read_review_packet` pins the
packet and runs alongside the supervisor's turn; the tool returns the same result
without waiting, and nothing is applied. Both orders' answers, the averages, the route
under each rule, and each call's latency and token counts are written as a
`review_quick_check.shadow` trace event (or `review_quick_check.strict_skip` in
`strict_skip` mode, which also records `auto_accepted_record_count`,
`auto_accepted_handle_count`, `skipped_reviewer`, `decision_id`, and per-record
`applied_route` / `skip_blocked_reason`). TraceReview shows both under
`review_quick_check`, and one log line carries the routes and averages. Question
texts, input caps, orders and thresholds form one versioned `Definition` in
`quick_check.py`; changing any of them needs a new wording id and calibration.
They are code constants rather than environment settings on purpose: every logged
run must stay comparable with the calibration it is measured against. The provider,
mode, request timeout, retries, and `VALIDATION_REVIEW_QUICK_CHECK_MAX_REQUEST_CHARS`
(a request-size batching limit outside `Definition` that leaves under-cap packets
byte-identical) are environment settings, validated at backend startup.
`VALIDATION_REVIEW_QUICK_CHECK_MODE=off` disables the check completely.

Calibration status of `v6-shadow`: in the original 2026-11-07 trial, only the averaged
lenient scope was analysed across both record orders, so the averaged scope and the
removal thresholds were calibrated there while the skip thresholds came from forward-only
scores. A subsequent 2026-12-15 two-pass (`forward` + `reversed`) head-to-head replay on
97 review packets (`1,076` scored cases across `dev` and `test`) evaluated both
`gpt-6-luna` and `gemini-decision-2` under the exact two-order averaged `strict` rule;
production enablement of `gemini` remains gated on a separate pricing-snapshot and
soft-clear review.

The supervisor chooses which records and answers are relevant. The full immutable
baseline, typed source when available, and other history remain accessible when
needed. Per-record access does not remove old validation findings, summarize away
evidence, choose scientific relevance in code, or grant paper-reading powers.
The locked review protocol encourages incremental assessment and recording of
supported decisions. Runtime compaction manages working context; the supervisor
must not invent a context allowance from anticipated transcript growth. It can
switch an unnecessary broad read to complete scoped source views while retaining
access to the full baseline. Partial reads never establish absence or completeness,
and details needed after compaction must be recovered through exact saved references.
Actual runtime admission, deadline and capacity stops still apply. This does not
add automatic review restarts or override a scientific needs-review judgment.

Changes to this locked protocol or the generated review-tool contract invalidate
previously frozen supervisor snapshots. Before executing an unstarted benchmark
or calibration case on an upgraded runtime, freeze its supervisor contract again
through the normal staging path. Keep completed runs and their usage receipts;
do not weaken exact-contract checks or replay completed work to refresh a pin.

## Observability and validation

Committed `validation_review.*` facts are emitted to the existing extraction
TraceReview timeline. Their IDs/SHA identify the exact durable body even when the
trace preview is abbreviated. Provider measurements include episode and
reservation IDs. The TraceReview analyzer groups review operations explicitly.
Sentry owns unexpected execution errors once, with a fixed sanitized message;
scientific outcomes and expected budget stops do not produce new errors.

Persistence tests use real PostgreSQL commits and concurrent sessions: reservation
races, parent quotas, restart/lease fencing, unknown usage, expiry, exact paging,
grouped decisions, idempotent publication and selected prerequisite waves. Fake
validator callbacks exercise the reusable executor without paid provider replay.
Unit tests cover provider admission, configuration, locked prompts and tool scope.

`test_canonical_review_runtime.py` composes the real SDK/tool and persistence
boundaries across chat, direct and saved-profile extraction, configured flow CSV
attachments, the serial batch worker, and fresh workspace review. Provider replies
are scripted: these tests prove history, dispatch and publication wiring, not
scientific quality or actual provider token cost. The trace assertion parses real
committed events and checks attempt/completion references, rejection/retry parentage
and exact selected-publication identity against durable history.

Executable settings contracts use `model_settings_contract`, which records SDK
JSON settings plus a versioned declaration of the actual retry policy. The default
factory registers that declaration against the unchanged SDK callable; budget and
backoff are read from the live settings. Change the declaration revision whenever
policy behavior changes without an already-declared parameter change. Unknown
callbacks fail explicitly; do not serialize functions with `repr`, infer closure
contents, or drop the policy from the contract. Resume reconstructs authorized
code and compares settings; it never executes a policy from saved JSON. Changed
policy/budget settings can require a fresh review round. Existing historical
records are not rewritten to claim a policy they never recorded.

## Acceptance coverage map

Producer composition and state-machine contracts are complementary evidence.
The canonical scenario runs the shared review meaning through regular/direct
chat, saved-profile extraction, configured flows, serial batch execution and both
workspace origins. It does not rerun every state-machine permutation in every
producer. The narrower tests below isolate the identity and failure boundaries;
run them as part of the final persistence/release gates rather than treating the
canonical scenario as a substitute.

| Contract | Focused evidence and producer boundary |
| --- | --- |
| Dependency waves and changed prerequisites | `test_validation_review.py::test_dependent_wave_waits_for_explicit_review_then_pins_selected_answer`; `test_chat_review_adapter.py::test_dependent_initial_work_reads_selected_prerequisite_only_after_review`; `test_curator_round_reuses_accepted_dependency_until_supervisor_explicitly_reconsiders` in that module covers the workspace adapter. Flow/batch use the same `ValidatorAdapter`; canonical flow/batch prove that wiring. |
| Shared executions and composite decision groups | `test_validation_history.py::test_shared_execution_and_grouped_cas_is_atomic` and `test_composite_units_and_pinned_prerequisite_selections` verify shared-execution identity, separate decision coverage and stale dependency refusal. Canonical producers verify grouped review through actual tools, not composite-result permutations. |
| Extraction-only and nonexecuted required validation | `test_validation_history.py::test_extraction_only_selection_cannot_claim_a_later_contribution_as_original`; `test_selected_value_authority.py::test_missing_execution_still_has_review_obligation`, `test_required_validation_cannot_accept_baseline`, and `test_unavailable_required_mapping_cannot_be_hidden_by_extraction_only_acceptance`. |
| Explicit empty results | `test_flow_lifecycle_execute_flow_sse.py::test_execute_flow_saves_and_replays_finalized_empty_extraction` tests the persisted API path; `test_executor.py::test_flow_preserves_finalized_empty_and_sibling_output` covers attachments and siblings. Empty extraction is not an invented validation attempt. |
| Accepted unresolved versus successful resolution | `test_canonical_review_runtime.py::test_canonical_flow_exports_accepted_unresolved_without_inventing_identifier` runs real flow-to-CSV with an explicitly unresolved answer and no resolved identifier. `test_selected_value_authority.py::test_unresolved_is_selectable_without_inventing_identity` and `test_curator_selected_authority.py::test_accepted_unresolved_revalidation_withdraws_override_without_claiming_resolution` check scientific state separately from review eligibility. Submission validation remains a separate contract. |
| Pending inspection and export | Canonical chat-adapter test refuses publication of the same source before review. `test_flow_review_steps.py::test_saved_extraction_remains_pending_until_actual_decisions` and `test_executor.py::test_fresh_flow_extract_inspect_then_next_step` cover saved flow state and inspection ordering. |
| Curator precedence and record scope | `test_curator_selected_authority.py::test_only_authorized_accepted_revalidation_replaces_exact_curator_version` includes later-edit protection; `test_chat_review_adapter.py::test_workspace_b_round_calls_only_b_and_retains_a_c` checks actual adapter dispatch. Canonical workspace cases execute fresh bootstrap/curator commands through real SDK review. |
| Exact historical publication | `test_selected_value_authority.py::test_exact_publication_survives_later_selection_and_failed_publication_rolls_back` checks the old published reference and atomic rollback; canonical producers compare selected CSV values and immutable originals. |
| Transport and prompt identity | `test_compatible_client_lifetime.py` uses real loopback HTTP alongside the websocket provider fakes, including same-named validator runtime copies and client cleanup. |

Paths in the table are under `backend/tests/integration/persistence` unless they
name `test_flow_lifecycle_execute_flow_sse.py` (integration root),
`test_executor.py` (unit/lib/flows), or `test_compatible_client_lifetime.py`
(unit/lib/openai_agents). Historical-reference reconciliation, production-derived
dev replay, full frontend/backend gates and measured budget/cost policy remain
release evidence; this map does not assert those tasks passed.

## Integration handoff and calibration

E/F/G must bind their real prompt/tool variants (compact, non-compact, single,
batch, saved custom validators), supply the selector refresh adapter, and include
`RECONSIDERATION_PROTOCOL` in validator invocations. Those tickets must replace
impossible follow-up guidance in any caller that lacks review/reconsideration tools;
D does not turn existing extractor prompts into supervisors ahead of activation.

ALL-1446 must specifically exercise small episodes: reserving an existing 128k
output ceiling against a 150k one-target initial pool leaves roughly 22k for input.
This conservative refusal is visible; D does not silently lower output capacity.
The fake-provider Runner test exercises the real factory, tools and measured seam
without production calls. It does not replace H's representative live calibration.

## Chat and direct-agent execution (ALL-1443)

Actual chat routes opt into `validation_review.chat.ChatReview` through the
server's `inline_chat_persistence` capability. Route labels alone do not activate
review: shared Studio, flow and benchmark runners retain their explicit lifecycle
until their own integration work. No deployment is implied by the integration branch.

The extractor's immutable artifact is planned and saved as a discoverable CHAT
result before initial validator work. The saved plan freezes target-to-binding
relationships, custom revision pins and executable definitions. Initial calls and
reconsideration use the same admitted durable work executor. Completion and the
normalized candidate recipe commit together; only explicit decisions publish a
selected checkpoint. Curation preparation checks that checkpoint against the same
source hash and refuses pending results. Initial validation is not repeated by
curation bootstrap.

A saved plan (`review_chat_plan`) and each selected-source plan
(`review_source_plan`) store every part their matches share once: the record
set a match was built on, its binding, object definition, field definition and
policy live in the body's `match_parts`, keyed by the SHA-256 of their canonical
JSON, and a saved match names those keys plus its object's position in the
envelope (`saved_matches.py`). A match on the body's own `envelope` names it
instead of storing a copy. Plan size therefore grows with the record count, not
with matches times records. Reading rebuilds every match of a body once on one
parsed copy of each part.

Candidate recipes retain the authenticated group context used for that exact
validator execution, separately from the scientific request and original plan.
Group-scoped bindings record normalized groups; unscoped bindings record explicit
null. Selected findings replay this immutable audit context, never current user
memberships or provider-supplied values. Live execution still checks current
permission independently. A historical recipe without this field cannot be newly
published: it requires a fresh authenticated validation/review round. Its source,
completion, decisions and previously stored checkpoints remain historical records;
replay does not backfill or rewrite them.

An accepted unresolved answer remains unresolved. Its declared descendant writes
have a separate `validator_unresolved_value_materialization` audit event so a
list element can retain the validator's outcome without permitting whole-list
replacement or falsely recording a validated identity.

After initial answers, the actual supervisor enters a bounded continuation with
its existing model, settings and policy. Direct/preferred/custom extraction resolves
the requested supervisor settings for this phase. The runtime replaces its tool
surface with review/history operations and removes handoffs and direct paper
readers. No generic agent dispatch, full extraction restart, workflow edits or
model-selected validator replacement is available. The bound follow-up tool may
invoke only the original configured extractor for an existing entry. A reconsideration uses the
saved binding and rechecks authorization/configuration before provider submission.
Validators retain supplied-context-only tools; they never inherit paper readers.
The supervisor delegates paper investigation to that extractor; workflow changes still require curator action.

Dependent initial validation can advance only after its configured prerequisites
have explicit current selections. Selector callbacks run without provider calls
and pin the exact selected prerequisites. A later retry is an explicit charged
reconsideration, not an automatic dependency rerun. Scientific acceptance,
including acceptance with caveats, belongs to the supervisor; readiness and
ownership checks are structural.

One durable document operation may discover several extraction artifacts. Its
`discovered_document_run` scope registers append-only coverage once per new
artifact, adding only the existing per-target/episode allowances. Policy,
existing episode deadlines and consumed budgets survive resume. All limits remain
configured through the existing `VALIDATION_REVIEW_*` environment settings.

Chat dispatch fences prevent a reconnect to the same turn/tool/input from blindly
resubmitting an uncertain extraction. Stop cancels active processing without
permanently cancelling the review episode. Saved results remain discoverable;
queued review work can resume, while ambiguous provider submissions are retained
as uncertain and are not replayed. Late validator answers retain their immutable
completion and candidate recipe. Expired work never gets an automatic fresh quota.
A genuinely new curator extraction request has a new durable turn and preserves
the earlier source/history.

Terminal `validation_review` metadata comes from the ledger, independently of model
prose. Pending results also get a visible chat notice. Source inspection remains
available, but selected exports and curation preparation cannot claim pending
results are complete. TraceReview's `validation_review.*` timeline includes saved
plans, coverage grants, executable validator configuration and supervisor phases.
Expected budget/deadline stops are pending outcomes; operational failures use the
existing sanitized reporting owner.

Before the first reviewer run and each continuation, the ledger must identify a unit some
review action can still change (`continuation.classify`): one the reviewer can decide
now (`continuation.decidable`, computed from `continuation.review_subjects`; the packet
uses the same test to offer an unreviewed validator answer again, while its other
handles may offer more) or one a re-check or reconsideration that is still left can
change. A validation unit has a subject to decide only while it has a
completed answer whose inputs are still current. A unit whose latest
decision in this episode is the reviewer's reject, defer or acknowledge-failure,
with no newer saved answer, follow-up request, contribution or source input for its
lineage and no follow-up or reconsideration left, stops with the typed cause
`reviewer_left_pending`. When every current cause is a `reviewer_left_pending` defer or
reject of a record and nothing can still be decided, the outcome names those records
as set aside (`continuation.set_aside`, see "Records set aside by the review" below);
any other cause, including acknowledge-failure, keeps flow status `review_pending`. A curator's reject, defer or
acknowledge-failure in this episode stops reviewer runs for that unit with
`curator_authority_required`, since the reviewer cannot override it. The check uses decision history, actors, sequences and
counts only, never the decision's reason. A targeted follow-up counts as left only
when `extraction_scheduling.followup_available` says so: the same four conditions
the request enforces (saved extractor support, a baseline record, this round's
per-entry count under the ceiling, and this round's total follow-up invocation
count under `VALIDATION_REVIEW_MAX_FOLLOWUP_ROUNDS`). Each targeted follow-up
invocation is also capped at `min(pinned_max_turns, VALIDATION_REVIEW_FOLLOWUP_MAX_TURNS)`,
returning a graceful `followup_turns_exhausted` (`not_applied`) outcome instead
of aborting the review. Repeated no-progress reviewer tool calls (including
identical read retries and repeated refused saves across packet refreshes) stop
the review with `repeated_tool_call_limit` once they exceed
`VALIDATION_REVIEW_MAX_REPEATED_TOOL_CALLS`; all three limits are captured in
`ReviewLimits` as part of the frozen episode policy. When targeted follow-up ran
for a record or its supporting child in the current review round without
returning a selectable `propose_retirement` contribution (including when the
follow-up exhausted its turn cap), `record_validation_review` refuses direct
retirement so valid staged records are preserved for acceptance or curator
review. When `select_extraction_contribution` attaches verified follow-up
evidence, it reconciles `payload.evidence_record_ids` in exact order with
`object.evidence_record_ids`, propagates evidence from an exclusively owned
supporting child (`has_no_review_row` with a single referrer) to its owning
parent via declared `object_refs`, materializes derived quote objects where the
owner declares quote-object references (without creating orphan review
obligations on subsequent revalidation), and syncs both
`metadata.evidence_records` and `metadata.extraction_metadata.evidence_records`.
The stall guard
(`VALIDATION_REVIEW_INITIAL_CORRECTIVE_CONTINUATIONS`) still bounds runs that make
no progress, and every stall is reported. When the ledger records an episode stop
such as `superseded`, that state supplies the stop reason. For a pending episode,
current causes take precedence over earlier refusals. Both stay in `causes`. The outcome's `pending`
list names each pending record once with a plain structural reason
(`curator_decision`, `cannot_check`, `not_accepted`, `not_decided`) and whether a
re-check is left. A curator's pending decision reads as `curator_decision` and an
acknowledged failure as `cannot_check`. A unit bound to the envelope itself has no
record and is named "the extraction as a whole". Chat saves each record's workspace label
with the outcome when review stops and renders the saved text only, for example
"Review finished with 1 record still pending: crb p13A (the reviewer did not
accept it, and no re-check is left)." Operational stops (cancelled, expired,
superseded, uncertain execution, retired document, unsupported state, a system
error that stopped a save) carry no `pending` list and keep the "Review paused"
notice; a reason whose code name reads as internals has plain wording
(`chat.PAUSE_WORDING`).

A new chat turn resumes an earlier episode only if it still needs review and has
no saved `review_supervisor_summary` for that episode. A saved summary closes
automatic review even when the reviewer left records pending for the curator or
the review ended at a handled stop. The summary and its original notes remain
available in the session. Each resumed chat result is reviewed against its own question.
`ChatReview.review_request` reads the stored user message of the result's
`chat_review.operation_turn_id`, and a missing message (or chat) refuses the review
with a history conflict instead of guessing. The supervisor handoff includes that
message as each outcome's `extraction_question`. For a follow-up about the same
data, the supervisor reuses the saved results and review history. For a question
about different data, it calls the appropriate extractor. A flow step reviews
only its own record against its own resolved step query (`FlowReview.review_request`).

Direct extractor follow-ups first use the resolved supervisor to interpret the
curator's intent. Continuing saved review does not invoke extraction. Only an
explicit fresh-extraction request permits the already chosen extractor; the
routing phase has no tools or handoffs and cannot select a different agent.
Its decision is durably fenced per turn. Lookup, Q&A and formatter calls are not
subject to the extraction fence. This ordinary intent-routing call does not
create a review episode or replenish any review budget.

The review phase has a separate trace name and decision actor, with the same
resolved supervisor model/settings and group policy. Its locked review prompt
replaces routing instructions; no instruction requests unavailable routing or
inspection tools. Prompt layers and actual tools are recorded for TraceReview.
Stop polls the shared cancellation signal during non-streaming review and
validator work; real answers that arrive after cancellation remain in history.
Each watcher owns a Redis client on its current event loop, reuses it across
polls, and joins connection cleanup before the loop can close. This prevents
short-lived batch document loops from borrowing or contaminating the HTTP
loop's shared connection pool. An unreadable stop signal is an operational
failure, reported through the existing sanitized review reporter; it is not
interpreted as permission to continue. Batch Cancel remains enforced by its
persisted status and document checkpoints; this connection lifecycle does not
add immediate interruption of in-flight batch provider calls.

Direct extraction presentation uses the current selected checkpoint, scoped to
the current extraction turn. Immutable originals are retained separately. The
HTTP stream emits `VALIDATION_REVIEW_STATUS`, the durable assistant payload saves
it, and the chat UI displays readiness independently of prose. Replaying a saved
direct response refreshes owned references and current selected values without
model calls or rewriting the historical transcript. Named-supervisor replay
preserves historical prose and refreshes the separate review status.

For direct chat follow-ups, each verified quotation has a turn-local handle
bound to its published `result_ref` and `evidence_record_id`. Two saved results
can carry different passages under one evidence ID. The responder selects
handles and the runtime renders the corresponding text and provenance in
selection order. Unknown handles produce an unresolved count alongside any
valid selections. A wholly unresolved selection fails. The same resolution
pass supplies the evidence summary, which displays the first valid revision
of each evidence ID once.

The D provider boundary still applies: hard review admission currently supports
OpenAI Responses with SDK HTTP retries disabled. Unsupported providers are not
silently switched and cannot receive unmetered review calls; their results remain
pending with an operational refusal in the review history. This is a release
constraint, not authorization to weaken admission or deploy the integration branch.

The review supervisor's explanation and expected stop reason are append-only
history facts, keyed by result, episode, actor and durable chat turn. Direct
presentation and replay include the latest saved explanation; named-supervisor
handoffs carry it even when a continuation invokes no extractor. Reconnecting
the same completed review turn reuses that outcome without calling the reviewer
again. When a later turn recovers an interrupted episode, its original budgets still apply.
Explicit Stop produces a saved interruption notice rather than a provider-error
alert. Restored chat badges are labelled as status at the time of the response;
current delivery and authenticated replay still read readiness from the ledger.
Only notes produced in the current turn are automatically appended to ordinary
named-supervisor or lookup answers; earlier notes remain reference context. Direct
saved-review presentation can show the latest notes alongside saved selections.
Browser-cache restoration also labels readiness as historical. A request-local
Stop flag survives SDK tool-task cancellation even when the SDK consumes the
cancellation exception; the outer chat wrapper still reports interruption.


## Targeted extractor follow-up (ALL-1444)

Historical extraction-only units without an attested original report
`historical_review_unknown`; the review tools do not offer baseline decisions
or automatic continuation for those units. Saved historical data remains intact.
Fresh captures without a supported saved extractor configuration also do not
receive automatic continuation for targeted extraction or validation of an
extraction contribution. Independent validation reconsideration remains available.


The supervisor owns scientific decisions and the large-scale review. It cannot
read/search the paper itself. It can ask the original configured extractor to
investigate existing entries with specialized instructions. The default
`VALIDATION_REVIEW_EXTRACTION_ATTEMPTS_PER_ENTRY=2` means the original extraction
plus one targeted follow-up per review round, not two retries. Multi-entry calls
charge each named entry that runs. Entries with no follow-up left are not investigated: the request
runs the rest and the tool result lists the skipped ones under `exhausted`; only a
request whose every entry is spent stops with `extraction_attempts_exhausted`
and lists every spent entry under `exhausted` as well. A round opens at an episode
admitted with `curator_round` (the curator's explicit request for another round,
`extraction_scheduling.review_round`), so each such round gives every record one fresh
re-check. The original review, machine renewals and independently admitted episodes
without a curator-round ancestor share one round. Within a round, new operation IDs,
turns, reconnects, reviewer runs, machine renewals and provider recovery do not
replenish the follow-up. Each review packet record carries `follow_up_available`
from `extraction_scheduling.followup_available`, the same structural conditions the
request enforces. The targeted follow-up protocol stays at version 2. Direct chat
saves the configured extractor contract, including builder completion guidance.
The runner binds tools and adds the on-demand tool note to a separate copy for
the provider. After a restart or in a workspace round, the catalog uses the
curator's current authenticated groups for access checks and group prompt selection.
Catalog agents render group rules in group ID order so the same memberships
produce the same instructions. The rebuilt extractor must match the full saved
contract to run. The scope rule (a record must be shown in the paper to answer
the question) lives in the review protocol instead.
Validation remains two total scientific attempts per target/binding lineage,
bounded at the paper level by the unified per-paper safety budget.

The actual specialist input includes original values/evidence, current selected
values, exact prior requests and answers, caveats, supervisor decisions/reasons,
new instructions and attempt state. A scoped history reader supplies exact paged
bodies when needed. Validators retain supplied-context-only tools. Follow-up
extractors retain only their configured paper tools and that history reader;
full builders, finalizers and arbitrary agent dispatch are unavailable. Follow-up
usage is recorded in the reviewer token category without a token ceiling; its
child budget does not consume reviewer-turn counts. Existing deadlines and saved extractor max-turn settings apply.
Original evidence stays read-only in supplied history. The follow-up workspace
contains only newly recorded evidence, collected from verified paper-tool outputs
before immutable contributions are retained. Both specialist phases log their actual
prompt/tool configuration and bind an application-owned prompt manifest for TraceReview.

The targeted provider output uses a separate strict transport schema. Arbitrary
proposed values travel as `value_json`, containing one complete JSON value (including
JSON quotes for strings). The phase decodes this once into native values before
retaining contributions. Duplicate keys, malformed JSON and nonfinite numbers fail
explicitly through the existing operational-error owner; no legacy shape or text
fallback is accepted. Stored proposals and scientific values keep their canonical
shape. The encoding instructions live in the output schema, leaving the saved
extractor's pinned follow-up protocol unchanged.

If a follow-up records evidence and proposes no changes, the curator still sees
the current record with its existing evidence. Removing the whole record requires
an explicit retirement decision. If a failure or interruption prevents automatic
handoff, the flow card shows the reason. When the pending review identifies a
single saved extraction with candidates, **Review saved extraction** opens that
record through the owner-scoped workspace. The review stays incomplete and flow
evidence export stays disabled.

Contributions are immutable proposals. The supervisor explicitly selects fields
and evidence before they affect current values. Collections require explicit
retain/revise/merge/split/add/retire relationships from the extractor. The runtime
checks identity coverage and ancestry, never infers scientific identity from text
or array positions. Nested split collections retain predecessor ancestry. A retained
or revised child moving under a new immutable parent receives a successor identity;
its original identity and consumed validation attempts remain in that ancestry. Original
items and earlier validator answers remain auditable; retired items are not deleted.
Affected validator inputs receive new version pins; unchanged siblings remain current.
A binding's input is its selected values, selectors, guidance and the evidence that
belongs to it (`docs/developer/supporting-evidence-contract.md`, "Which request
evidence a binding receives"). Selected evidence tagged to the corrected fields
therefore changes only the bindings that read those fields; untagged or unclaimed
evidence reaches every binding on the record and so changes all of them. A binding
that declares a record-wide evidence selector changes whenever the record's
evidence grows. Each re-validated binding costs one extra attempt.
Curator edits have authority and cannot be silently overwritten by source selection.

A compound identity can live at the object root or inside a nested value. Its
internal root address is empty; external field-edit paths must still name a field.
Scoped revalidation authorizes the complete declared identity, including unchanged
identifier/name members, rather than all fields below its container or only the
changed leaves. Membership comes from the exact edit event and immutable checkpoint
identity audit. Match the unique audit for the event's patch within that revision's
appended audits: one save can edit several identities, and client patch IDs can
repeat across revisions. Missing or ambiguous historical evidence fails explicitly; no
current package definition or inferred value similarity replaces that evidence.
Only a fresh accepted matching validation can release the specifically authorized
override version; unrelated fields, rejected/incomplete answers and later curator
edits retain their authority. Mirror writes remain part of the source identity's
atomic edit. Copied mirror values do not establish authority to revalidate their source.
Saving, withdrawing or restoring an identity does not itself dispatch validation.

Selected-source assessment uses the same saved binding and attempt ledger.
Merge/split successors inherit predecessor attempt depth. Episode retry pools can
use the existing document allowance, but every charge also reaches the unchanged
parent pool. A source revision never grants a fresh document/batch quota.
A no-new-information result may remain unresolved without a redundant validator
call. Assessment completion and submission readiness remain separate facts.

## Configured flows, batch and frozen benchmarks (ALL-1444)

A flow extraction step claims a durable owner/document/session/run/node fence
before invoking its extractor. Inline capture saves one FLOW result and starts the
shared validator pipeline once. Automatic, opted-out, replacement, supplemental
and profile choices compile from the saved flow into a binding allowlist. Custom
validators keep their saved revision/receipt. The review supervisor cannot dispatch
agents outside that configured set. Profile mappings must remain exactly pinned.

The step stays open until recorded selections make the current episode ready, or
until its review sets the remaining records aside (below). The next configured step,
formatter and curation handoff cannot advance on prose.
Repeated calls and recovery do not rerun initial extraction or validation. An
interrupted/pending step keeps its source/episode references available for inspection.
The flow emits distinct review_pending, review_exhausted or interrupted terminal
outcomes without claiming completed output. Batch stores these per document and
counts them separately from successful and failed documents. Shared batch admission
credits each newly discovered immutable artifact once; shared retry pools stay fixed.

Frozen supervisors pin review protocols, actual tool schemas, limits and scientific
policy layers as `supervisor-review/v2`. Old or incompatible snapshots require an
explicit repin; they cannot silently adopt live review settings. No paid provider
replay is part of the focused regression suite.

### Cutover and diagnostic evidence

Apply migrations through `c1d5e6f7a8b9` with review workers drained: targeted work
kind/policy, immutable flow-step fence, batch outcome columns/enums, and the
lineage-aware episode pool. Existing charges, originals and parent limits remain
intact. These migrations are forward-only; do not delete review history to recover.
This integration branch is not a deployment or production release.

TraceReview's committed `validation_review.*` facts retain specialist context,
request/contribution/source-selection references, decisions and work outcomes.
Use their artifact/fact IDs and SHA to retrieve exact history instead of interpreting
a truncated preview. Unexpected operational failures have one sanitized Sentry
owner; scientific uncertainty, no-new-information, and expected budget stops do
not create failure alerts. Source text and raw provider exceptions must not be
added to Sentry messages.

Retiring the cumulative token fields changes the frozen benchmark review contract.
Existing frozen supervisor benchmark sources must be explicitly repinned before
replay; they are rejected by contract comparison rather than silently adopting
the new policy. The migration does not edit those scientific snapshots.

### Incomplete-round lineage

An explicit workspace revalidation derives prior review coverage from immutable
history, not the envelope publication pointer. A review that records no decisions
may never publish an envelope, but it still remains part of the review history.
Coverage can reference older historical episodes without runtime admission; a
new runtime round separately links to its last admitted predecessor. Neither
relationship creates acceptance or changes selected scientific values.

Preparation uses the new episode fact sequence as its recovery boundary, including
abandonment and admission facts. Later facts cannot change that round’s derived
predecessor on retry. An already admitted round retains its recorded predecessor,
policy, charges and deadline when resumed. Only an explicit curator request may
create a new round after an admitted review; automatic bootstrap cannot claim
curator renewal.


## Completed assessments with unresolved extraction fields

`record_validation_review` can accept an extraction-only assessment with optional
`unresolved_fields`, each containing an exact plain payload `field_path` and an
`explanation`. List elements are named by index, for example
`classification_notes[1]`. The supervisor chooses the uncertainty; code validates ownership,
field existence/type and selection version, then binds the field to stable history
anchors. Structured resolvable identities keep their validator-owned contract.
Missing executions, unreviewed records and pending investigation remain incomplete.

The immutable accepting decision owns the assessment. Its current selected
projection derives `validation_review.assessment_unresolved` findings, preserving
actor, decision, selection and source provenance without changing extracted data.
Review may complete and export its requested TSV columns. CSV and TSV cells hold
each value as stored: an open finding of any kind never adds a mark to a value, and
a flagged empty value shows the requested missing-value display like any other
blank. Unsettled findings block external submission. They do not create a new
automatic-retry or unfinished-flow recovery UI.

One kind of mark remains in values, and it never comes from a finding: a validated
value whose own stored state says the validator did not resolve it. A declared
resolvable value reads `UNRESOLVED`; a value with a declared label and identifier
reads `label (unresolved)` (or `label (ID, unresolved)`) when its declared `state`
leaf is not a resolved state or its declared identifier is empty beside a label
(`value_display._resolvable_text`, `_mapping_text`). Separately, a stored word
outside its controlled vocabulary reads `Invalid value (word)`.

Three optional record-row export fields carry the review's own state and text; none is
in any default layout (`export_fields.REVIEW_FIELDS`):

- **Review status** (`object.review_status`): `accepted` when no manifest blocker
  reaches the record, `set aside` while a finished flow run's set-aside fact covers it,
  and blank otherwise (unreviewed, revoked, or pending in a review that has not
  finished). A Review status column is what puts set-aside records in an output. It is a row field only for sources that declare a field
  catalog (pack and custom-profile records); unprofiled general results offer no
  review fields, so their set-aside records are always left out of files.

- **Review uncertainty** (`object.review_uncertainty`) joins the record's open
  `validation_review.assessment_unresolved` findings in finding order, each as
  `field: explanation`, separated by ` | ` (explanations are free text and may
  themselves contain ` | `). The field is the column label the record's source
  declares for exactly that stored path (a pack field's `payload_path`, a custom
  profile's `profile_path`); generic records, list elements and other undeclared
  paths show the stored path, except that a list element whose list field declares a
  label shows that label and its position counted from 1 (`items[2]` reads
  `Items 3`; `_uncertainty_field_label`). An absence doubt without a field shows its
  explanation alone. Empty when there are none.
- **Review reason** (`object.review_reason`) copies the `reason` of each decision the
  record stands on: for every eligible manifest unit of the record, the accepting
  selection fact its entry names (`selection_id`, see `selections._selected_unit`
  and `projection.standing_decision_reasons_in_transaction`, read in the same
  transaction as the published projection). The record's own unit reads first,
  unprefixed. Each validator binding unit on the record follows in manifest order
  as `field: reason`, labelled like Review uncertainty. A binding target names its
  record (`object_target`) and its stable source location (`stable_path`, or
  `absent_anchor` for an absent optional input); a declared decision unit is a
  child target of its binding and takes the binding's location, so the units of
  one composite binding share its label. A binding on the whole record has no
  field and reads unprefixed. A later accept of a unit replaces its reason; a later
  decision that selects nothing (reject of another answer) leaves it. A unit a
  finished flow run's set-aside fact covers reads the reason of its current defer or
  reject instead, even when an earlier accepted value still stands; no other unit
  reads its current decision. A unit whose acceptance was revoked adds
  nothing, and the cell is blank when no unit of the record has a standing or
  set-aside decision (or the record is unreviewed). The reason read is skipped when a
  step's saved selected fields do not use Review reason (`executor._shows_review_reason`). A curator's own accept is shown like the reviewer's. Under the
  current obligation model a record has either its own unit or binding units,
  never both.

Review uncertainty and Review reason are copied text only. Packaged and
custom-profile sources declare all three in the selected-fields catalog; generic
sources have no declared catalog, so guided output reads the two text fields as row
fields, like `object.payload.rationale`. Like a declared pack field, they are on every
object row (None when empty), so a JSON bundle's field catalog lists them, with
examples only of stored text. All three are left out of a source's
`schema_fingerprint`, so saved field layouts stay current.

In the existing curator field editor, **Save and confirm** explicitly acknowledges
an uncertain field even when its value is unchanged. Changed values or explicit
confirmation create durable curator overlays and settle that field's finding.
Collection editors show each affected item and explicitly confirm the listed
uncertainties using individual leaf anchors. Ordinary collection edits settle
only changed assessed leaves; unchanged siblings remain uncertain. Size-changing
collection edits with open assessments require explicit confirmation because
positions alone cannot identify which item changed. Active curator authority is
preserved by subsequent edits even if the review assessment is later revoked.
Opening the editor, saving an unchanged value without confirmation, or editing a
neighbor does not settle it. Rebuilding selected output replays curator authority;
new machine judgments cannot silently override it. TraceReview exposes the explicit
review input/result and finding provenance.

Typed `review_pending`, `review_exhausted` and `interrupted` flow outcomes retain
their reasons through persistence and replay. They do not become generic server
failures or imply a completed export. Genuine provider and persistence failures
retain their reporting owner and cannot be hidden by a later review-stop event.

### Records set aside by the review (ALL-1561)

A record the reviewer deferred (left for a person) or rejected (did not accept) no
longer stops a flow run. `continuation.set_aside` reads the typed causes only: every
current cause is `reviewer_left_pending` with decision `defer` or `reject`
(`selections.SET_ASIDE_DECISIONS`), no unit is still eligible, and every pending unit
belongs to a record. Anything else (an outage, acknowledge-failure, a curator's
decision, an operational or unknown state, exhaustion, interruption, a stall, or a
unit on the whole extraction) stops as before. `continuation.terminal` returns the
records as `set_aside` with the manifest hash they were read from.

`FlowReview.finish_review` then passes the flag to `flow_steps.finish`, which, in
the same transaction that completes the step, accepts the not-ready manifest only
when its hash is the one the flag was read from and records one immutable
`review_set_aside` fact (an episode child: manifest hash, record and unit targets,
the blockers, and each blocked unit's head version). A fact therefore exists only for
a completed step. The step outcome gains `set_aside_record_target_ids`. Nothing is
decided for the records: their heads keep the reviewer's defer or reject, the
manifest keeps its blockers and `ready` stays false.

The fact covers a later manifest (`selections.set_aside_in_transaction`) while every
current blocker is one it recorded and each blocked unit keeps the head version it
recorded. A curator deciding some of the records removes their blockers, so the rest
stay set aside and exports still work; anything new (another decision on a set-aside
unit, a new answer, any other blocker, a new review round) leaves the fact behind
and the strict rule applies; the export refusal then says that a curator deferred or
rejected a record the run set aside (`selections.CURATOR_HOLDS_SET_ASIDE`), and the
viewer returns that result with `held_by_curator: true` and no records. A record is
"set aside" only while a covering fact names
it; everywhere else (ordinary chat reviews, stopped flow reviews) nothing is set aside
and previews, Review status and Review reason behave as before.

Readiness relaxes in one place: `finalize_output_projection` reads the publication
with `set_aside_ok=True` (`selections.require_ready_or_set_aside`). Submission, curator
restore and curation preparation keep `require_ready`, so Review & Curate shows the
set-aside records as undecided candidates and sending the paper stays blocked
(`domain_envelope.machine_review_pending`) until a curator decides them.

The published projection keeps set-aside records with their extracted values
(`projection.read_current_projection_with_reasons` returns the pending records, by the
`record_lifecycle.counts` lineage rule, and the covered set-aside ones). Inclusion is
decided per source (`output_projection._shows_review_status`): a source's set-aside
records are in an output only when the output has a plain Review status column (no
transform) for that source and the source declares the field. A transform over the
field (count, a label or value map, a template, a literal), a filter, a sort or a
grouping does not include them, and a source with no declared catalog never
contributes them. A cell override on a plain Review status column is refused
(`_override_errors`). Objects a set-aside answer contributed (validator
contributions hang under the envelope, so blocker lineage misses them) follow that
answer (`projection.contributed_records`, matched by
`metadata.selected_contribution.completion_id`). Otherwise `_set_aside_rows` leaves out their
object rows, the evidence and finding rows naming them, and envelope-level evidence
rows only they cite. `set_aside_included` counts the set-aside records whose rows
reach the output after filters and limits; `set_aside_left_out` is the rest. The same rule holds for CSV, TSV,
JSON and chat tables. When every record is set aside the empty output is intentional
(`empty_reason: all_records_set_aside`). FILE_READY and CHAT_OUTPUT_READY carry
`set_aside: {included, left_out}`; a completed FLOW_FINISHED carries the run summary
(`executor._build_set_aside_summary`), which batch stores in
`BatchDocument.review_details["set_aside"]` and preferred chat flows repeat on
RUN_FINISHED. `GET /api/curation-workspace/flow-runs/{flow_run_id}/set-aside-records?document_id=`
lists them read only (`flows.set_aside_records`). Benchmarks score such a run as
completed from its saved extraction, set-aside records included. Runs saved before
this change have no set-aside fact and stay as they stopped.

### Work ownership and cancellation

The inner work heartbeat renews delivery ownership independently of scientific
packet construction. It locks only its work row, verifies the exact token and
unexpired claim, and reads episode status without taking scope, artifact, or
episode write locks. It neither reopens an episode nor grants scientific authority.
Provider admission still locks scope, artifact, episode, then work in that order,
and atomically rejects stale work before committing its reservation. Both validator
and targeted-extraction executors renew ownership while submitting claimed work.

Cancellation cancels queued validators and drains running validator threads before
their accounting owner exits. A cooperative stop prevents subsequent provider
admissions; already-running calls retain their usage and exact late answers.
An in-flight reservation transaction is also drained before work is classified.
If cancellation prevents the reservation from ever returning to its caller, no
provider request was sent: reconcile zero tokens while retaining the admitted
turn charge. Reconciliation of genuinely sent requests remains allowed after
ownership loss. No lease extension changes a frozen scientific deadline or grants
another attempt. The frontend Stop response remains immediate; backend cleanup
can wait for the current provider invocation to finish.

### Unsupported configured lookups

A configured preflight refusal is a reviewable `validation_source_input` fact,
not a validator answer or absent biological data. Its `unsupported_preflight`
discriminator records the policy and explanation alongside the selected input.
Initial dispatch, selected-source rebuilding and dependent waves all apply the
same preflight before scheduling a provider call. Supported requests still run.

The supervisor reads the existing `applicability_ref` and can accept the
limitation only with `absence_assessment="unresolved"`. This completes review
while retaining field-level uncertainty; it does not confirm an identity or
waive submission requirements. `omission_supported` and `acknowledge_failure`
cannot finalize an unsupported lookup. Exact fact/hash, current lineage and
prerequisite checks apply just as they do to optional-input applicability.
Source changes are reevaluated; no synthetic completion or historical conversion
is created. TraceReview retains the fact content and explicit decision.

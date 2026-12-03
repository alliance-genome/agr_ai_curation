# Validation history foundation (ALL-1439)

This is the first part of the ALL-1438 integration series. **Do not deploy this
runtime change independently.** The foundation captures immutable facts; it does
not install the supervisor review loop or make current materialized values
reviewed. ALL-1441 supplies selected-value projections, ALL-1442 supplies review
operations and budgets, ALL-1443/1444 integrate chat/flows, and ALL-1445 supplies
curator controls. ALL-1440 owns evidence version authority; ALL-1446 verifies the
complete cutover.

## Authority and identities

`validation_artifacts` owns the immutable typed extractor output and normalized
prevalidation envelope, source document hash, producer, owner and source scope.
Capture occurs before inline dispatch, independently of final extraction-row
persistence. A curator-authored artifact is explicitly labeled. A historical
observed artifact has no invented typed extraction or supervisor decision.

`validation_facts` contains immutable targets, shared executions, logical
attempts, completions, runner receipts, scheduling outcomes, decisions and
selection versions. Bodies are content addressed in `validation_bodies`.
PostgreSQL triggers reject updates and deletes, including deletes of archived
checkpoints. Current `validation_heads` are mutable indexes, not historical
truth. Application document/envelope deletion does not cascade into history.
Access requires ownership of the live source or an owner-scoped retirement
marker after source removal (see the document retirement contract below).

A producer identity is unique within owner/source scope. Retries must reuse it
only for the same baseline. Each real dispatch has a distinct operation identity;
redelivery of that identity must contain identical frozen requests. Equal answers
from different attempts remain distinct facts. One deduplicated/batch execution
can cover several logical targets. Runner receipts describe an **agent execution**,
not a fabricated count of provider requests. They pin available prompt text,
model/settings, tool schemas, input and execution revision, and link the existing
runtime-history scope/trace. Callable prompt text is explicitly unavailable in
this receipt; provider request usage remains in the existing runtime/cost ledger.

The runtime passes server-assigned object and nested element IDs in sidecar
metadata. A binding target replaces positional indices with element IDs.
`reorder_element_projection` requires an explicit permutation of those IDs,
including when two payloads are identical. `retire_element_projection` updates
surviving positional aliases and nested sidecars. Existing curator remove actions
commit retirement with their checkpoint; rollback rolls back both. Never guess
an element's identity from scientific labels or equality of values.

New objects materialized by a validator are separately labeled contributions.
They are not extraction originals or accepted selections. Existing materializers
are still provisional projection writers in this integration branch. Consumer C
must replace their automatic writeback with selected-value projection, including
explicit identity maps for collection replacement/extension; unsupported collection
rewrites are rejected before the materialized envelope is returned. This foundation's reorder and
retirement APIs must be used rather than reconstructing identities from indices.

## Service contract

Use `src.lib.validation_history.runtime` at authenticated producer/runner
boundaries and `store` for structural persistence. Do not expose `store` directly
as an LLM tool. The caller supplies trusted actor identity; D must derive it from
the server runtime and enforce curator override and review-episode policies.

1. `capture_extraction` freezes a baseline and registers object/element identities.
2. `begin_jobs` / `begin_execution` commits requests, evidence, execution links and
   current target/ancestor versions **before** calling a provider. No history
   transaction or row lock spans the model call.
3. `complete_jobs` / `complete_attempt` records a real answer separately from an
   operational failure. Cancellation records interrupted. Abrupt process death
   leaves a begun attempt with no invented completion. Recovery must reconcile
   these explicitly before retrying; D owns dispatch/recovery policy.
4. `apply_decisions` uses expected-version CAS and an explicit entry per target.
   A grouped decision is all-or-nothing. It can select an exact completion or a
   nonhistorical baseline. Code validates structure and freshness, not scientific
   status, explanation words or caveats. Completed unresolved answers can be
   selected. An incomplete/failed execution cannot be accepted as an answer.
5. `read_fact` returns an immutable exact version; `list_history` paginates by
   monotonically increasing sequence using `VALIDATION_HISTORY_PAGE_SIZE`.
   All reads recheck owner/document/source scope. Do not read bodies by hash through
   an unauthenticated endpoint.

Execution/scheduling, completeness, scientific outcome, review and selection are
separate. Scheduling can record no validator, zero item, opt-out, inactive,
missing input, unsupported preflight or a flow skip. These do not fabricate model
attempts. Dispatch integrations record their actual outcomes; later D/F scheduling
must use the same contract for decisions those consumers introduce.

Retirement hides an item from current use without deleting facts. Restoration
appends an event on the same identity, clears selection and leaves review pending.
Replacement creates a new target and an explicit link. Retiring a parent blocks
child dispatch and acceptance. Late answers are retained; changed target lineage
prevents their acceptance even after restoration. C must apply active ancestry to
current views/exports, while pinned historical reads stay exact.

## Readers and storage

New `validator_results` entries contain version-2 descriptors, not full answers.
`read_validator_original` resolves them through authorized facts and frozen input.
Known version-1 references remain inline and unchanged in migrated envelopes;
the containing extraction must already be authorized before reading them.
Manifests label the latest attempt, never imply that latest means accepted.
Offline TraceReview reports external-body availability explicitly instead of
pretending the full answer is present in the trace.

Checkpoints archive exact envelope revisions. New checkpoints store immutable
structural deltas; repeated growing history is not copied into every archive.
Historical migration imports only the current revision it actually observed;
earlier unavailable revisions stay unavailable. Reconstruction time grows with
checkpoint ancestry. Periodic compaction/anchors are not implemented; any future
retention/compaction work must preserve every externally pinned revision and may
not delete canonical history.

## Coordinated schema/worker/reader cutover

| Component | Before cutover | Required at coordinated cutover |
| --- | --- | --- |
| Schema | Existing current envelopes and inline results | All foundation migrations applied; immutable tables/triggers/indexes present |
| Old workers | Existing runtime | Drained, or explicitly interrupted and reconciled; no mixed old/new writers |
| Historical data | Known current projections, possibly no envelope | Explicit import completed or source reported for manual reconciliation |
| New producers | This branch records baseline and input facts | All A–G producer paths and supervisor review enforced; H verifies |
| Exact readers | Old inline bodies/current revisions | Version-2 authorized readers and archived revisions deployed together |
| Current consumers | Provisional automatic materialization | C accepted-selection projection and retirement filtering |
| TraceReview | Inline originals | External-reference-aware analyzer deployed with runtime |

After draining workers, run in the migrated backend environment:

```sh
python -m src.lib.validation_history.migration --workers-drained --all
# Or reconcile a specific source:
python -m src.lib.validation_history.migration --workers-drained --extraction UUID
python -m src.lib.validation_history.migration --workers-drained --envelope ENVELOPE_ID
```

The command stops on unsupported or ownerless data, prints successful source IDs,
and is safe to rerun. It never executes validators. Historical source payloads
are retained unchanged. An existing source-linked envelope is imported from its
observed checkpoint after matching document, source owner and adapter scope, without rebuilding
it through newer converters or changing its original source hash. Sources without
an envelope are first normalized using
the existing historical normalizer and then imported with original unavailable.
No old result is expanded into an invented attempt count or decision.

With explicit approval to retain old-format results rather than convert their
scientific structure, add `--retain-legacy-results`. Every recognized old
`objects` envelope, specialized semantic-list output, and validated curation-prep
summary is reported as `disposition: retained_unchanged` with its source ID and
reason. Historical preparation-owned checkpoints are also reported explicitly
when the same owner, document and adapter match and a validated preparation
reference identifies the exact source UUID or recorded source alias as well as
the envelope and domain pack; source links are not inferred or reassigned. These rows and their payloads remain untouched; they are not reported as
converted or approved. With `--all`, existing saved envelopes are still imported independently. A targeted
`--extraction` exclusion does not import its checkpoint: use `--envelope` explicitly.
Retain the complete JSON-lines report as release evidence and reconcile every
exclusion against the pre-import inventory. Current-shaped malformed payloads,
unknown formats, and ownerless sources still stop the import. This option does not
restore old converters or create new scientific structure from legacy fields.

There is no review-off switch or old-worker compatibility fallback. Keep the
series unreleased until H passes. Recovery is forward-only: stop incompatible
workers, repair/retry failed imports and roll forward the coherent application.
Downgrades that destroy immutable history are deliberately rejected. Database
backup/restore procedures remain required before the eventual production cutover.

## Verification

Real PostgreSQL fixtures in `test_validation_history.py` cover concurrent and
conflicting completions, request mutation, source ownership, grouped CAS,
retirement/restore/replacement, identical-element reorder, existing curator
remove rollback, custom-flow success/failure/cancellation, exact checkpoint
reads, historical imports and checkpoint growth. The existing inline persistence,
flow checkpoint and manual-profile persistence tests exercise shared integrations.
Unit fixtures replace only history I/O boundaries where a test isolates dispatch
or materialization; they are not evidence of durable storage by themselves.

## Foundation review clarifications

- Review CAS `version` is separate from `lifecycle_generation` and
  `selection_generation`. Deferral/rejection of another alternative does not
  consume or stale an unchanged answer. Retire/restore/replace/source edits
  invalidate affected input ancestry. Prerequisite pins name an exact accepted
  selection and its selected-input generation; its transitive inputs must still
  be current. Review never triggers an implicit model call.
- Pack bindings may declare `decision_units` (key plus result-field names).
  Profile mappings declare groups using their output slot names. Groups must
  partition all outputs without overlap. A group is indivisible; no declaration
  means the entire binding is one unit. No scientific independence is inferred
  from field names. One completion can cover several independent unit heads.
- Attempts freeze declared coverage, source ancestry, typed prerequisite pins,
  dispatch wave and available earlier completion IDs. Available provisional
  wave results are **not** accepted prerequisites. D/E/F populate explicit
  selected-prerequisite inputs at their review boundary. Budget scope IDs are
  derived from artifact/target, not LLM-supplied strings; D owns budget charging.
- Existing curator identity edits produce new target IDs, replacement links and
  new descendant identities in the same transaction as their checkpoint.
  Removed fields/items are retired. Parent input generations are invalidated
  conservatively. List reordering rebases both field and element sidecars.
- Materialization rejects whole-list/whole-element rewrites without an explicit
  identity map before returning the new envelope. Declared indexed descendant
  writes preserve identity. This provisional restriction is replaced by C's
  explicit contribution/selection projection contract.
- Schema-invalid model output is retained as an incomplete answer with its raw
  body. Provider failures have no fabricated answer. A failed pre-call receipt
  write is an operational unknown state, not a scientific failure. Sentry uses
  fixed-message exceptions with severed chains; sensitive SQL and provider text
  are excluded.
- Result descriptors do not cache mutable review status. Readers report
  `requires_history_read`; exact decisions remain in history. Trace summaries
  give a follow-up count without falsely claiming an empty question list.
- Owner identity is the authorization boundary. Document-backed artifacts also
  require current document ownership, or a recorded owner-scoped retirement when
  the source document has been removed. Source session IDs partition immutable
  identities and are checked exactly, but are not independent user ACLs.
  Authenticated document-less chat uses a null document source, not a fake PDF.
- `VALIDATION_HISTORY_PAGE_SIZE` controls history facts per page (default 5).
  Capture registers all fields/elements in one transaction rather than one
  authorization/transaction per element.
- Drain workers **before Alembic** and the maintenance import. The importer can
  archive a missing current revision as historically observed without inventing
  earlier revisions. Runtime delta writes verify their predecessor hash.
- The executable transition fixture is
  `backend/tests/fixtures/validation_history/transitions.json` and is replayed
  against PostgreSQL for downstream implementers.

Removing a PDF from the active library retires its immutable history rather than
purging it. Shared document cleanup appends an owner-scoped retirement marker in
the same transaction as removing current SQL projections. Source files and
search/vector records may still be removed by the existing deletion workflow.
The recorded owner can read the baseline, attempts, and exact archived checkpoint
with its original document/session scope after removal. New dispatch, selection,
or restoration is blocked; late in-flight completions remain auditable. A rolled
back deletion also rolls back retirement. This does not expose another owner's
history or recreate the removed source document.

## Validator source boundary (ALL-1440)

Validators consume supplied extractor context and database/ontology lookups. They
cannot retrieve paper text or create/change source evidence. Package tool metadata
marks source access with `paper_source: true`; builder tools are also prohibited
for validator result contracts and explicit validator dispatch. Authoring, saved
revision restoration, flow preflight, catalog construction (including group tool
additions) and final dispatch enforce this boundary. Invalid saved configurations
must be re-saved; they are not silently stripped or given a different fingerprint.

The validator request includes its scoped evidence records directly. Removing the
old workspace tools must not remove the source context. Missing context can be
reported as questions/limitations; it does not initiate extraction. Batching policy
is unchanged. Validator responses never write source evidence back into envelopes.

`domain_packs.evidence_snapshot.EvidenceSnapshot` resolves explicit evidence IDs
inside an already-authorized exact artifact/checkpoint payload. Callers authorize
and load that revision first. There is no global/latest lookup, text join, or new
amendment ledger. Rich canonical source records and agreeing quote projections
resolve to an actual stored source record; conflicting known source fields remain
ambiguous, and complementary fragments are never synthesized into a new record.
Export support, quote summaries, inspection and navigation anchors share this
resolution. Historical source bodies and extractor revision histories stay exact.

This updates the coordinated cutover's validator/reader rows: incompatible old
workers must be drained, and these readers and role restrictions ship together.
The integration series is still not independently deployable. C owns accepted
annotation values; D owns supervisor review and redispatch, not paper access for
validators.

## Concrete validator result replay

Immutable candidate recipes retain the actual registered validator result class
and a SHA-256 digest of its complete JSON schema. Replay reconstructs that class
with the retained validation request as context. It does not downcast specialized
results, discard their fields, or call a provider again. A configured flow can
execute a different validator from the original binding; replay recovers that
exact route from the scoped execution and review plan while retaining current
source objects and checking the underlying binding/object contract.

The schema digest intentionally includes descriptions and Pydantic-generated
schema structure. The snapshot in
`backend/tests/unit/lib/validation_history/validator_schema_digests.json` makes
changes to any registered validator contract visible in CI. Do not refresh it
blindly: review the impact on retained recipes and establish an explicit recovery
or migration plan first. Description-only edits or dependency upgrades can change
the digest too. Python validator logic is not hashed; replay still validates the
payload against that logic and its saved request context.

Missing, unavailable, changed, or no-longer-valid result contracts fail with a
history conflict requiring a new authenticated validation and review round.
This also applies when curator edits or override withdrawal rebuild selected
values. Failed publication rolls back its decisions and checkpoint; previously
published exact snapshots remain readable. Do not mutate immutable recipes or
guess the schema of historical results to make them replay. Before the initial
coordinated rollout, inventory candidate facts in each environment and account
for pre-descriptor development workspaces separately.

## Whole-record retirement after targeted extraction

A targeted extractor can return `propose_retirement` with a reason, uncertainty,
and available evidence references. It cannot retire a record itself. The bound
supervisor tool `decide_record_retirement` approves or declines that exact retained
contribution. Approval records an immutable decision, retires the original root,
rebuilds applicable coverage and validator inputs, and publishes the current
projection in one transaction. Decline records the decision without changing the
source. Changed surviving validator inputs require assessment; unavailable inputs
remain non-runnable. Existing scientific attempt allowances are unchanged.

The SDK transport validates shape; application validation retains structurally
invalid entry proposals as non-selectable history without losing valid siblings.
For a record with a saved output structure, an entry's proposed values are applied
at save time to its payload the way a selection applies them, and the payload is
checked as it will be at publication (its keys, fixed identity and attributes)
(ALL-1561). Each issue belongs to the proposed fields at, above or below its path,
compared by whole path segments; an issue related to none (a required sibling left
missing) belongs to the proposed fields in the same object. A path that cannot be
written (a missing list item) is refused as `unwritable_path`. Selectability is
decided from every issue; only the issue lists shown are bounded by
`GENERIC_PROFILE_MAX_ISSUES`. A selection never takes two overlapping fields (one
contains the other) together, so each overlapping field is checked on its own over
the other fields, which keeps the result independent of proposal order, and the
group is stored as `overlapping_fields`. Fields that cannot apply are stored under
`unselectable_fields` (`{field_path: {structural_failure, issues}}`) and the other
fields stay selectable. The entry is `selectable: false` with `structural_failure:
output_structure_conformance` only when every proposed field fails or an issue
belongs to none.

The follow-up tool result (`request_targeted_extraction`) carries `not_selectable`
when anything in it cannot be selected: one item per contribution with its
`contribution` reference, `entry_id`, the entry-level `structural_failure` and
`structural_issues`, `unselectable_fields` and `overlapping_fields`. A selection or
retirement that names such a proposal, field or overlapping pair is refused as a
`StructuralRefusal` conflict whose `issues` list each field and its reason. Every
issue the review sees has `candidate_id` (the record: its entry id at save time),
`field_path`, `reason`, `expected` and `message`.

A null, at any depth of a proposed value, on a field the structure declares
`required: false, nullable: false` means "leave the field out", the same at save
time and when the review selects the value, so a change written as a dotted path or
as a nested object gives the same result. A required field stays refused and a
nullable field keeps its null. Only the declaration decides. When applying a
selection fails the structure anyway, the review tool result lists the issues; the
log records declared paths and rule names, and an undeclared or proposal-written
path only as `<undeclared, depth N>`, never record values or extractor-written keys.
An executable extractor contract pins this transport schema. Old contracts remain
readable but cannot perform a new targeted follow-up with the changed protocol;
`fresh_extraction_required` is returned before provider execution or admission.

### Retirement by the reviewer (ALL-1502)

The review actor can also retire a record itself, without an extractor
recommendation, when it judges that the record does not answer the curator's
question. Scope is separate from identity validation, so this applies whether or not
the record has validator answers. It does so with `action: "retire"` on any of the
record's `D` handles in `record_validation_review`, giving a reason and, optionally,
`E` handles from the same packet; several retire handles of one record become one
retirement, and another decision for the same record in that call is refused.
`reject` is different: it records an opinion and leaves the record pending.

Code does not judge scope. It checks authority (a review actor, `actor.type ==
"agent"`, in its own open round; curator decisions, curator row decisions, curator
edits and curator-authored records block retirement, and in a curator-requested round
the records the curator asked to re-review cannot be retired by the reviewer, either
directly or by approving an extractor recommendation), the round's record scope,
structure (an active whole record present in the current source; a record item's
pinned version), and the packet's `source_state_sha256`, which pins every record's
lifecycle. The record's validator bindings leave coverage through the same
publication as an approved extractor recommendation; surviving validator inputs that
change are returned as `affected_bindings` with the `selection_id` to pass to
`validate_selected_extraction_source`.

Each retirement save gets one `record_retirement_decision` fact whose identity has
`decision: "retire"`, the actor, the reason and the source digest; the body has
`origin: "review"`, the cited packet evidence, the previous obligations and the exact
entry of its first named record. The fact belongs to the review episode.
`related_records` holds the other affected entries and their reasons. Each additional
reviewer decision keeps its own evidence, and each automatic removal names its
parents in `supporting_for`. Extractor-recommended retirements have
`decision: "approve"` (or `"decline"`) and `origin: "extractor_recommendation"`, with
the contribution as parent. The retire decisions, source update, coverage revision and
publication run in the same transaction as the save's other decisions, so a conflict
anywhere applies nothing. `record_retirement.retire_in_transaction` is the shared core;
code can call it for another review actor. Restoration, record counts, exports and the
retired-records panel treat both kinds alike; the panel omits the extractor
recommendation when there is none.

### Source envelope integrity (v0.11.6)

Every save that changes the source (reviewer retire, an approved extractor
retirement recommendation, a curator restore, `select_extraction_contribution`)
starts from `projection.source_envelope_in_transaction`. The source holds source
values and the findings it owns. It leaves out validator-contributed objects
(`validated-reference:*`) and every finding derived from a validator answer or a
review assessment (`projection.derived_finding`: a saved answer reference, a
pending answer, or a review assessment), including the findings anchored on those
validated references. `rebuild_selected_envelope` uses the same source, so it no
longer filters findings itself; it derives findings again only for the selected
answers and the current assessments, and a pending answer's findings stay out until
it is selected. A retired record leaves with the findings whose object or
field reference names it (`projection.without_records`). The adapter validates the
source once where it builds it, and validates the source and validator matches it
publishes.

A record another current record still refers to (its `object_refs`, or the objects
its `field_refs` name) is retired only together with it: a retire or an approval
that would leave such a reference is refused with a recoverable conflict naming the
referring record. The reviewer sees its workspace label and target ID. A curator
using Remove record sees its label. Direct curator removal, reviewer retirement
and approval of an extractor recommendation each remove reachable metadata-only
supporting records that no surviving record references. A batch evaluates all named parents together.
The save response maps automatically removed targets to their parents in
`supporting_records`. Restoration follows the saved `supporting_links` within
that retirement action. A reference outside the restored family that still
points to a removed record produces a conflict naming the record to restore first.

If the built source or what a save publishes still fails `DomainEnvelope`
validation, that is a system error, not a review conflict: the save applies
nothing, review stops with `source_projection_invalid` (never retried), the backend
logs it at ERROR with structural identifiers only, and
`audit.report_operational_failure` reports it once. Chat shows "Review paused: a
system error stopped a save before it changed anything, and it was reported."

Workspace history exposes retired records even when there are no active rows.
Explicit curator restoration preserves the original identity and history, restores
pending coverage, and does not schedule a model or renew an allowance. A later
explicit revalidation uses the normal curator workflow. Retired draft caches are
excluded from active counts, default validation and submission. All-retired current
exports are explicitly empty, with headers when configured; earlier exports remain
unchanged. TraceReview retains the proposal, decision, restoration and source-input
facts alongside tool calls. No historical backfill is required.

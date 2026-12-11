# Selected validation values

Validation completion and scientific acceptance are separate facts. The runtime
retains each normalized proposal with its exact immutable completion; it does not
write the proposal into the annotation. `validation_history.selections` declares
review obligations before selectors and execution, including work that cannot run.
An unresolved but structurally complete answer can be selected. An incomplete
answer can receive an opinion, but cannot satisfy publication readiness.

`publish_decisions` is the shared transaction boundary. It applies version-checked
decisions, rebuilds from immutable extraction/curator targets and selected result
recipes, writes a content-addressed projection and selection manifest, checkpoints
the envelope, and refreshes existing workspace draft projections. A failure rolls
all of these writes back. The lock order is artifact before envelope. Package
mappings and profile whole-record checks still determine structural validity.
Composite identities cannot be assembled from different answers. Validator-created
objects name their exact contributing completion and receive immutable targets in
that same transaction.

A new review episode does not erase the prior selected value. Current inspection
may show that value with pending episode readiness. Final export requires an exact
publication for the current episode. Reject records a review decision; revoke is
the explicit operation that removes a selection. Retired targets never revive
because a delayed answer arrives. Every historical publication remains readable
within its original owner/document/session scope.

Curator clear deliberately blanks identity. `selected_value_action=withdraw_override`
exposes only a currently eligible selection, otherwise a blank identity.
`restore_selected` requires `selection_reference` naming an exact historically
ready publication of the same artifact. These operations use the existing curator
permissions, before-value and revision checks. Profile actions address the whole
identity container. Typing an old value no longer automatically restores an old
validation snapshot.

`inspect_results(result_view="accepted")`, formatter projection, and submission use
the shared publication reader. Original and post-validation inspection remain
separate historical views. A normal workspace readiness check consumes the selected
publication instead of launching another validation episode; explicit forced
validation can start reconsideration. Existing required-field rules and curator
submission/waiver permissions remain in effect. Historical data without explicit
review is inspectable but is not silently approved for a new finalized export.

Exports pin selection references in metadata and formatter receipts. Different
content, selected manifests, format, descriptor or flow branch produces a different
file identity. Exact repeats are idempotent. Older files retain their content.
TraceReview exposes selected publication references, episode IDs and pending-answer
markers. Pending review is a product state, not an operational Sentry failure.

The next umbrella tickets provide supervisor decision tools and orchestration.
Dependency waves pause pending review; their resume caller must use
`selected_prerequisites` and `ValidatorDispatchJob.history_prerequisites`, which
are rechecked when the attempt starts and when a selected result is read. A prior
completion ID by itself is never an accepted prerequisite. No review-off fallback
or deployment switch is supplied by this foundational change.

## Controlled vocabulary selections

Persisted review rows list eligible identity containers in
`metadata.cv_picker_paths`, including concrete list indexes. A package registers
its catalogue provider by validator package and agent through the curation
adapter registry. The binding supplies scope and output paths. A protected
identity requires explicit `allow_protected_picker: true` on its binding.
Manual edits and finding waivers retain their own restrictions.

Use `GET /api/curation-workspace/sessions/{session_id}/envelopes/{envelope_id}/cv-options`
with `object_id` and `field_path`. The response has `envelope_revision` and
`options`. Each option contains an opaque `candidate_key`, a `label` and package
`details` for display. Use the revision and key in a PATCH to `/field` on the
same envelope.

```json
{
  "session_id": "3ce73b52-3681-4556-a62f-ea164583aa64",
  "envelope_id": "example-envelope",
  "object_id": "record-1",
  "expected_revision": 4,
  "field_path": "relation.name",
  "operation": "replace_identity",
  "candidate_key": "<key returned by cv-options>"
}
```

Omit `before`, `value` and history actions. The server reads the current
identity, resolves the scope again and bypasses the list cache to check the
selection. A stale revision returns 409. An unknown or out-of-scope key returns
422. Reload options after a scope or revision change.

The saved `curator_override` records `verified_on_server` and the selected
key in `selected_from`. The edit settles the value's open findings through the
ordinary atomic identity audit. After replaying all active edits, publication
checks the key against the final identity and binding scope before settling
the regenerated findings. Replay adds no history events. Submission repeats
the scope check. The original validator answer, its explanation and independent
findings remain intact.

For an editable picker field, `restore_selected` reads the identity from the
referenced publication and retains the usual curator permission checks.
Restoring a historical identity grants no new catalogue verification. Where
manual overrides are disallowed, select a current option to verify the value.

## Curator revalidation authority

A curator override is an immutable `curator_value` event, separate from source
extraction targets. Checkpointing a curator edit records the event and rebuilds
and pins the selected projection in the same transaction. Replaying selected
recipes never recreates or rewrites old execution history events. The publication
reference pins the checkpoint revision as well as the selection manifest.

The authenticated `POST /sessions/{session_id}/review-operations` command accepts
an explicit Revalidate action with optional advisory `guidance`. Its request ID
makes delivery idempotent. The server captures replacement authority as of the
request, including the authenticated actor, requested records and exact overlay
history cutoff. Autosave, history reads and structural snapshot refreshes cannot
create this authority. The workspace's record control and all-records dialog
submit these durable commands; only the worker performs model execution.

During execution and review the curator value remains current. Only explicit
acceptance of a structurally complete answer from this episode can supersede the
pinned override. Failure, incomplete output, rejection, deferral and later curator
edits cannot consume that authority. Accepted unresolved answers remain unresolved.
Contributing records retain their old edited versions in history; an authorized
replacement does not copy human edits to a different record. Ordinary publication
without explicit revalidation keeps active overlays and refuses to drop an edited
contribution. Withdrawal removes override precedence even when the selected
identity is unchanged, preserving the selected resolution state and source wording.

Episode coverage records configured, permitted opt-outs, inapplicable group
bindings and optional non-executable declarations separately from required work.
Missing authenticated group context, required missing inputs and failed execution
remain pending. Exemptions never invent a successful attempt or automatic review.

Submission readiness consumes current publication and never starts review execution.
The explicit validation API starts at most one episode per envelope in a session
request, retaining the scoped intents for all requested candidates atomically with
that episode. Display aliases are not replacement authority: exact declared field
paths and explicit mirror paths determine that scope.

Curator edits republish current selected values. Pending answers and their findings
remain in the immutable history ledger; supervisor consumers must query that ledger
rather than assuming every pending finding remains in the current projection.

An ordinary parent-object edit records independent changed leaves as separate
immutable curator facts linked to the original edit event. Single-field revalidation
can replace only the authorized leaf covered by its accepted result. Declared
compound identities and their explicit mirrors remain one atomic fact. A child-only
request cannot authorize a whole-collection replacement. A newer edit creates new
facts and remains protected from earlier intent.

Replacement coverage uses stable destination anchors frozen with each validation
attempt, not list positions. Reordering a list cannot authorize replacement of a
different item's curator value. New or previously null objects are decomposed into
independent leaf changes. Structural aggregate edits (such as changing a collection's
length) cannot be safely replaced by leaf validator results: explicit revalidation
returns a conflict naming the structural edit; individual-field validation cannot
replace that aggregate edit. It does not silently release a newer
leaf edit and expose an older aggregate value.

## Transaction boundaries and failed preparation

Commit immutable source envelopes before validation opens independent history
transactions. Flow persistence and curation preparation own these short source
transactions; they do not commit a caller's prep record, review session, or edits.
Validator attempts and outcomes commit independently. The final envelope checkpoint
still uses the original revision as its concurrency guard, so a later checkpoint
cannot be overwritten by an earlier request.

First validation of a manual profile record prepares a source whose identity
includes its immutable content hash. Candidate linkage remains in the caller's
transaction. Cancellation or a failed final checkpoint leaves the source and audit
history intact while rolling back linkage and draft changes. An exact retry adopts
the original preparation; a changed draft creates a distinct source. Unlinked manual
preparations are excluded from envelope discovery, direct inspection and benchmark
export until candidate linkage commits.

Publication reads after a checkpoint use
`read_published_projection_in_transaction` with the caller's session. This retains
scope, integrity, revision and readiness checks without opening another connection
that waits on the caller's artifact lock. Model execution and its history writes
must not reuse that open checkpoint transaction.

First-manual source adoption also checks candidate linkage and the originally loaded
draft version/content. A concurrent draft save or first validation returns a 409
conflict instead of attaching stale source. Autosave that loaded an unlinked
candidate must recheck that state under lock before saving; if validation linked
it in the meantime, autosave returns 409 so the caller reloads the envelope-backed
record. Model execution holds no draft lock; final draft checks follow the artifact
lock order. Unvalidated manual profile records cannot bypass review by remaining
unlinked: submission explicitly blocks them until a selected publication exists.

The manual preparation visibility rule is derived from live candidate linkage,
including after a candidate is removed. Historical source/checkpoint reads remain
available through the immutable audit ledger; an unlinked manual source is not a
current workspace annotation.

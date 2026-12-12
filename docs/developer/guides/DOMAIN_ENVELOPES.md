# Domain Envelopes and Domain Packs

Domain envelopes are the 0.7.0 curation data contract. They replace
candidate-shaped extractor payloads as the semantic source of truth for new
domain-pack runs. Review rows, draft fields, export payloads, submission
payloads, and frontend tables are projections over persisted envelope objects at
a known revision.

This guide is grounded in the implemented runtime:

- Core schema: `backend/src/schemas/domain_envelope.py`
- Domain-pack metadata schema: `backend/src/schemas/domain_pack_metadata.py`
- Registry and validation policy: `backend/src/lib/domain_packs/`
- Persistence and checkpoints: `backend/src/lib/domain_envelopes/`
- Workspace materialization: `backend/src/lib/domain_packs/materialization.py`
- Flow validation attachments: `backend/src/lib/flows/validation_attachments.py`
- Export and submission readiness: `backend/src/lib/curation_workspace/session_submission_service.py`
- Alliance package metadata: `packages/alliance/domain_packs/`

For the release-pinned Gene Expression 0.7.0 flow, including the LinkML commit,
curator fixtures, validation behavior, export handoff, and non-Alliance
domain-pack walkthrough, see
`docs/developer/guides/GENE_EXPRESSION_0_7_0.md`.

## Source of Truth

For new domain-pack runs:

1. Extraction agents produce `DomainEnvelope` objects.
2. The runtime persists those envelopes as revisioned checkpoints.
3. Object, finding, history, and projection indexes are regenerated from the
   stored envelope JSON for the current revision.
4. The curation workspace materializes review rows from persisted envelope
   objects.
5. Export and submission services read envelope objects and revisions, not
   legacy normalized payloads, when assembling domain-pack payloads.

The remaining `CurationCandidate` rows are workspace projections. They carry
`envelope_id`, `object_id`, and `envelope_revision` so the workspace can join a
curator-visible row back to the envelope object it represents. New domain-pack
materialization sets candidate metadata such as
`semantic_source: domain_envelope.objects`; `normalized_payload` is intentionally
empty for those projected rows.

Legacy candidate/prep payload code may still exist for old sessions, migration
coverage, and non-domain-pack paths. Do not extend that code as a parallel source
of truth for new domain-pack work.

## Envelope Shape

`DomainEnvelope` is provider-neutral. It does not require Alliance LinkML,
curation database tables, or a specific LLM provider.

Important fields:

- `envelope_id`: stable envelope identifier.
- `domain_pack_id` and `domain_pack_version`: metadata package that defines the
  object semantics.
- `objects[]`: extracted `CuratableObjectEnvelope` records.
- `validation_findings[]`: findings attached to objects or fields.
- `history[]`: audit events for extraction, validation, curator edits, export,
  and submission.
- `metadata`: domain-pack-owned metadata outside the semantic object list.

Objects carry either a durable `object_id` or an extraction-time
`pending_ref_id`. Field references use object refs plus relative JSON field
paths such as `gene.symbol` or `evidence[0].snippet`. Object identity does not
belong inside field paths.

The schema validates object and field references inside the same envelope. A
finding or history event cannot point at an unknown object, and a field ref must
resolve inside the target object payload.

## Domain-Pack Metadata

Domain packs define the semantics that the core envelope deliberately avoids
hard-coding:

- schema refs and provider refs,
- model definitions,
- curatable object definitions,
- field paths, field types, required flags, enum/model/object refs,
- fixture packs,
- validator metadata and validator bindings,
- workspace display metadata,
- export/submission behavior and provider projections.

Metadata is validated through `DomainPackMetadata`. Pack IDs and versions are
strict, object and field references must resolve, and fixture packs must point at
known object types.

Keep shared runtime behavior project-agnostic. Alliance-specific LinkML classes,
AGR curation database projections, and submission adapters belong in
`packages/alliance/domain_packs/`, Alliance package Python modules, and package
metadata. Do not add Alliance-only assumptions to the core envelope schema.

## Advisory capability inventory

Catalog entries and Agent Studio object metadata expose the same derived
`capabilities` summary. It is descriptive, not authorization or a global
selection gate. Source facts remain available alongside the summary:

| Dimension | Authoritative source | Interpretation |
| --- | --- | --- |
| Pack lifecycle | Domain-pack `status` | Independent of object maturity and operation availability |
| Model/object/field maturity | Each definition's `definition_state` and notes | A stable object can belong to an in-development pack |
| Schema | Object `schema_ref`, otherwise its referenced model's schema | A reference does not prove full conformance or submission readiness |
| Generic extraction | Object `metadata.generic_extraction.stageable` | Explicit eligibility for generic staging, not every extraction route |
| Other extraction/builders | Installed agent `agent.yaml` tools and their registered runtime implementations | Not inferred from pack lifecycle; inspect the live agent/tool catalog |
| Validation | Matching pack/object/field validator bindings and their states | Active and under-development binding counts remain distinct |
| Review | Object `metadata.workspace_display` and installed workspace adapters | Display configuration alone does not prove adapter operations |
| Export | Object `metadata.export_behavior` plus exporter readiness checks | Preserve explicit blockers and declared behavior |
| Write/submission | Object `metadata.write_behavior` plus submission services | Absence of a declaration is not permission to write |

The summary uses `unspecified` when the source cannot establish a capability.
Its `extract` dimension reports **generic staging only**. Builder availability,
authorization, and operation-level readiness still require their own live
checks. Validator counts deduplicate matching binding IDs; they do not promise
that credentials or runtime dependencies are healthy.

In the Alliance package, the generic reagent candidate remains stable and
generic-stageable despite its in-development pack and absent schema/validators.
Gene mention evidence likewise combines an in-development pack with a stable,
schema-referenced, stageable, validator-backed, export-ready definition.
Neither example grants submission permission. Disease/gene-expression and
allele/phenotype/GO facts must be read independently from their own metadata.
No metadata maturity corrections were justified by this audit.

General PDF continues to inspect the class catalog and choose a specific class
only when its declared fields fit. Unmatched exploratory shapes can use
`generic:generic_object`; repeatable custom shapes belong in a separate
profile-bound agent. Advisory capabilities cannot widen a saved profile.

## Validation

### Extractor guidance

`CuratableObjectEnvelope.validation_guidance` is an optional short advisory
sentence scoped to one finding. Supported builder stage/patch tools retain it
outside the domain payload; materializers attach it to the finding's validation
objects, not shared references or unrelated findings. Custom profile-bound
generic staging also accepts it without relaxing the profile's attribute schema.

Extractors should convey relevant rules from their configured prompt and
case-specific paper context, distinguishing rules from facts and keeping verified
evidence separate. Do not copy whole prompts or document instructions. Validators
treat guidance as advisory, check source/database support, and may disagree or
return unresolved; guidance never directly writes resolved fields.

The shared selector builder carries the sentence into
`DomainValidationRequest.validation_guidance`. Request identity and dispatch
deduplication include it. Single and batched model inputs retain it during
compaction; builder trace snapshots and saved validation-request review details
retain it too. Omission remains valid. There is no additional model call or forced
signoff, and static tests do not guarantee that a model forwards every useful rule.

### Metadata-driven validation

Automatic validation is metadata-driven. `DomainPackValidationRegistry` reads
`metadata.validators` and `metadata.validator_bindings` from the domain pack,
object definitions, and field definitions, then normalizes them into:

- active and under-development validator bindings,
- required/export-blocking field policies,
- field-level flow replacement/skip policy,
- Agent Studio validation attachment options,
- binding matches against envelope objects and fields.

Each active binding under `validator_bindings.active` carries curator-facing
text next to its `display_name`. `curator_label` is one imperative sentence
naming what the check confirms and against what. `description` is one or two
plain sentences on what the check does for the record. `when_off` states the
consequence of turning the check off and is only allowed when the binding sets
`allow_opt_out: true`. Developer detail (which package validator the binding
routes through, alignment notes) belongs in `definition_notes`. The registry
passes `curator_label` and `when_off` through to every attachment option, so
the Agent Studio envelope metadata payload exposes them alongside `label` and
`description`.

`run_domain_envelope_structural_checks()` handles deterministic structural
checks such as required fields and writes new `ValidationFinding` records back
into the envelope. Under-development bindings are metadata visibility only; they
are not runtime validation findings. Active bindings are executed through
package-scoped validator dispatch and materialized as resolved or unresolved
validator results.

Bindings that require provider/group authority declare `group_scope` in the
package-owned metadata. `required_any_active_group` contains canonical group
IDs and is matched only against authenticated or durably persisted curator
groups; extracted provider values never make a binding eligible. Optional
`provider_value_field_paths` and `allowed_provider_values` identify payload
fields and explicit package-owned values that should agree with the eligible
group scope. A conflict preserves the extracted value and adds a field-addressed
finding unless `allow_cross_provider: true` is declared.
Generic bindings remain eligible for an authenticated empty group set.

Dispatch records the normalized scope, trusted group identity, and eligibility
reason in binding audit metadata. Missing trusted context skips scoped bindings
with a field finding. Multiple groups may activate distinct targets, while two
scoped bindings claiming the same target are skipped with a deterministic
ambiguity finding. Group identity participates in result finding identity only
for scoped bindings, preventing stale provider-specific reuse without changing
provider-neutral finding identities.

Trusted group authority is persisted in the envelope's server-owned
`authenticated_context`, not domain-pack `metadata`. The canonical checkpoint
writer removes payload-supplied values, records only groups supplied by an
authenticated server path, and preserves the last trusted snapshot when a
background checkpoint has no new claims. An authenticated empty group set is
stored distinctly from missing context. Workspace snapshot and flow finding
reuse compare this normalized group identity for scoped bindings; generic
bindings keep their provider-neutral reuse behavior. TraceReview exposes the
bounded `validator_group_scope_audits` signal from binding audit entries and
finding dispatch details.

Active validator `input_fields` must use explicit selector objects. Supported
selector sources are `payload`, `envelope_metadata`, `object_metadata`,
`evidence_record`, `object_ref`, and `literal`. Active payload selectors are
checked against domain-pack object fields, with pinned provider `schema_ref`
slot/attribute metadata used only when the domain-pack field list cannot prove
the path directly. At runtime, selector failures become structured findings
such as `selector_missing`, `selector_ambiguous`, `selector_unresolved_ref`, or
`selector_missing_field`; active validator dispatch must not pick a first object
ref or guess through sibling objects.

Findings are targeted with `object_id`/`pending_ref_id` plus `field_path` where
possible. Stable finding IDs are derived from the envelope ID, code, severity,
message, target, and details when a validator does not provide one.

### Lookup Attempts

`lookup_attempts` is an audit trail, not only a failure marker. AGR lookup tools
return structured attempts with:

- source tool and method,
- provider,
- attempted query,
- target projection,
- lookup status,
- candidate count,
- resolved ID and label when available,
- explanation,
- optional error metadata.

Because attempts record each query made during lookup, a result can have
transient or not-found attempts even when the top-level lookup later succeeds
after retry or a detail fetch. Consumers should use the top-level
`lookup_status` for final outcome and preserve `lookup_attempts` for audit,
validation, and debugging context.

A successful lookup is not enough to resolve every declared field. When
domain-pack `expected_result_fields` say that a result value validates an
envelope field, that value must be present in the lookup response. If the lookup
partially succeeds but omits a declared result value, validator dispatch returns
an unresolved result with the missing projection context; materialization records
an open field-level finding.

Shared status constants live in `backend/src/lib/lookup_status.py`; the backend
tool and packaged Alliance tool both use
`backend/src/agr_ai_curation_runtime/agr_lookup.py` to avoid drift.

## Validation Findings and Curator Review

Target envelope-backed extractors return ordinary extraction result schemas.
They do not return field-patch contracts, retry envelopes, or target-specific
correction wrappers. Biological validation belongs to package-scoped validator
bindings, and unresolved validator outcomes are represented as
`ValidationFinding` records on the envelope.

Extractor and validator tool boundaries are part of the contract. First-pass
extractors read papers, call document/evidence tools, and may use the narrow
species/provider/taxon context helper for paper-grounded organism context. They
must not use broad database/entity lookup tools to resolve final gene, allele,
disease, chemical, phenotype, ontology, reference, relation, or data-provider
identity when an active validator binding owns that resolution. Those final
fields are resolved by validators from `DomainValidationRequest` inputs and then
materialized back into envelope findings or objects.

Validators return structured decisions and facts such as resolved values,
resolved objects, missing expected fields, candidates, lookup attempts,
curator-facing messages, and explanations. Materialization records those results
as findings without asking the extractor to rewrite the target envelope.

Curator-facing changes use review-row and field-edit semantics. A curator may
edit bounded fields, waive or resolve findings when policy allows it, or leave a
finding open for later package or data work. The envelope revision and history
remain the durable record, and review rows are regenerated from the persisted
envelope revision.

## Persistence and History

`write_domain_envelope_checkpoint()` commits the next envelope revision in one
transaction. It verifies the expected revision, stores the full envelope JSON,
regenerates object/finding/projection indexes, appends unseen history events,
and commits.

The indexed tables are read models:

- `DomainEnvelopeModel`: current envelope JSON and revision metadata.
- `DomainEnvelopeObject`: current object index with payload JSON and validation
  state.
- `DomainValidationFinding`: current finding index.
- `DomainEnvelopeProjectionIndex`: provider/domain-pack projections.
- `DomainEnvelopeHistory`: append-only history events by event ID.

Revision checks matter. Workspace, export, and submission requests should carry
the expected envelope revision when they depend on a specific reviewed state.
Stale revision writes or submissions must block instead of silently using newer
data.

## Materialized Review Rows

`DomainPackMetadataReviewRowMaterializer` regenerates review rows from envelope
objects and domain-pack metadata. It returns one `DomainEnvelopeReviewRow` per
non-`metadata_only` object. Display labels, secondary labels, summary fields,
schema refs, model refs, evidence anchors, validation summaries, and projection
keys all come from the envelope and metadata.

The curation workspace still stores projected candidate rows so existing review
session mechanics can assign, accept, reject, and navigate rows. For domain-pack
runs those rows point back to `domain_envelope.objects`, and draft fields record
their source field paths.

When a workspace response includes `review_rows` for every distinct envelope ID
and revision requested by its candidates, the UI replaces the cached rows for
that session and request set. A refresh can change labels even at the same
revision. If coverage is incomplete, the UI requests rows for each distinct
pair and displays any query error in the workspace.

Starting an edit cancels a pending background reload for that session so the
older response cannot replace the local draft or its review rows. Adding an
object first flushes pending edits. Once creation succeeds, a failed refresh
closes the dialog and reports that the object was created.

Curator field edits use field-path patches against the envelope object payload.
The envelope revision and history remain the durable record; the UI row updates
after projection refresh.

## Export and Submission

Export and submission readiness is computed from domain envelopes at the
expected revision. Readiness blockers can come from:

- missing domain-pack metadata,
- stale envelope revision,
- missing envelope or object,
- non-stable schema/object/field definition states,
- domain-pack export behavior metadata,
- missing required export context,
- required/export-blocking field policy,
- unresolved error/blocker validation findings,
- adapter-owned readiness checks.

Readiness blockers carry `envelope_id`, `object_id`, `field_path`, severity,
status, code, message, provider refs, projection refs, and details. Curator
overrides only unblock when metadata or field policy allows the override. A
reason is required only when that specific policy explicitly asks for one.

Export and direct submission payloads include:

- `domain_envelope_candidates`,
- selected envelope snapshots,
- readiness blockers,
- expected envelope revisions,
- adapter-selected target details.

For a custom direct-submit confirmation, the payload builder can implement
`build_confirmation_summary(*, payload, submission_state)`. The preview service
calls it after preflight when the request includes the payload. Return a
`SubmissionConfirmationSummary` with ordered groups of label/value fields and
optional ready-state context, or return `None` for the generic readiness view.
The service returns this metadata in the preview response's `confirmation_summary`
field. Readiness and blockers continue to determine whether submission is enabled.

Submission results append `submitted` history rows with target result history,
external references, warnings, validation errors, and submission state.

Direct submission is a durable idempotent outbox workflow. The execute request
must supply an `idempotency_key`, and adapters receive that same key with every
mutation. Core persistence commits the payload-bearing attempt as `pending`,
atomically claims it as `sending`, and only then invokes transport. Confirmed
results transition to `succeeded` or `failed`; timeouts and untyped transport
errors transition to `unknown`. A `sending` or `unknown` attempt may only use
the adapter's read-only reconciliation hook, so a client retry cannot blindly
repeat an external mutation. Confirmed failures may be retried against the same
attempt and key. Terminal attempts retain an append-only transition history and
become cleanup-eligible after `SUBMISSION_ATTEMPT_RETENTION_DAYS`; unresolved
attempts are never removed by retention cleanup. Backend lifecycle maintenance
elects one database-wide cleanup leader and purges eligible attempts outside
the submission request path every `SUBMISSION_ATTEMPT_CLEANUP_INTERVAL_SECONDS`.
Follower workers retry leadership on that interval so cleanup continues after
the current leader stops without multiplying purge scans by worker count.

## Agent Studio and Flow Builder

Agent Studio exposes domain-envelope metadata through
`domain_envelope_metadata_catalog_by_agent()`. The frontend renders:

- domain-pack display name, status, schema refs, and provider refs,
- source-of-truth notes,
- object definitions and field paths,
- definition state and notes,
- validation attachment counts,
- active/under-development validation state,
- required/export-blocking indicators.

Flow Builder validation attachments are derived from domain-pack metadata.
Defaults are applied to extraction nodes by
`apply_flow_validation_attachment_defaults()`. Active validators are enabled by
default. Under-development validators remain visible metadata and do not carry
required, blocking, or flow-replacement runtime policy.

Custom validation agents are regular flow steps. Their steering prompts are
stored as normal node configuration and should target envelope objects, field
paths, or curator questions.

When Agent Studio AI Chat answers validation questions, it should use the live tool
chain instead of static prompt memory:

1. `get_domain_envelope_state` for saved envelope objects, validation findings,
   history, and stable object or field references.
2. `get_domain_pack_validation_plan` for active validator bindings,
   under-development metadata, flow replacement/supplemental context, and
   validator-agent IDs.
3. `get_prompt(agent_id=<validator agent id>)` when a validation plan names the
   validator agent and the curator needs to inspect that validator's prompt,
   tools, or group rules.
4. `get_domain_envelope_review_rows` for curator-visible review rows as
   projections from envelope objects.
5. `get_export_submission_readiness` for export/submission blockers, overrides,
   and readiness checks at an expected envelope revision.

This separates attachment capability state from current validation findings and
from export/submission blockers. Do not infer validator behavior from agent
names, legacy candidate/prep payloads, or static docs when these tools can
inspect the current runtime state.

## Adding or Updating a Domain Pack

1. Add or update the package-owned `domain_pack.yaml`.
2. Define schema refs, model definitions, object definitions, and field paths.
3. Put provider-specific refs in metadata, not core schema fields.
4. Declare validators and validator bindings in metadata.
5. Mark required/export-blocking fields and flow replacement/skip policy intentionally.
6. Add fixture packs with concrete envelope examples.
7. Add or update package conversion/export/submission adapters when needed.
8. Add contract tests under `backend/tests/contract/alliance/domain_packs/` for
   Alliance packs or neutral tests under `backend/tests/unit/lib/domain_packs/`
   for provider-agnostic behavior.
9. Update Agent Studio and flow tests if metadata changes what curators see.

## Grounding Rules

Only make LinkML or live curation DB claims when grounded by code, tests, cached
schema metadata, domain-pack provider refs, or an explicit source-of-truth
check. If a doc needs a claim that is not exposed by implemented code/tests and
source access is unavailable, omit it or block the work rather than guessing.

# Alliance Domain Packs

Alliance domain packs live in this package-owned directory so LinkML and
curation-database grounding stays outside the provider-agnostic envelope models.

Each `domain_pack.yaml` defines the Alliance-specific interpretation of a
provider-neutral `DomainEnvelope`:

- pinned Alliance LinkML schema refs and provider refs,
- model definitions and curatable object types,
- field paths, required flags, field metadata, and curator-edit policy,
- validator metadata and validator bindings,
- workspace display/projection metadata,
- export/submission behavior and adapter targets,
- fixture packs with concrete envelope examples.

The base scaffold defines shared object-role conventions and pinned Alliance
LinkML schema references. Concrete packs such as `gene_expression`, `gene`,
`allele`, `disease`, `go`, `chemical_condition`, and `phenotype` keep LinkML and AGR
curation DB grounding in package metadata, fixtures, and Alliance package Python
adapters instead of adding those fields to core schemas.

`topic_entity_tag` differs: LinkML has no topic-tag model yet, so it pins ABC's
topic-entity-tag API and ATP terms in its `abc_contract` metadata and keeps ABC's own
field names. It is review-only and registers no export or submission path.

For new domain-pack runs, the persisted domain envelope is the semantic source
of truth. Workspace review rows, candidate rows, export bundles, and submission
payloads are projections over envelope objects at a known revision.

Review fields expose optional `primary_label` and `identifier_text` for display.
Read them together on the field or, for lists, on each `resolution.values` entry.
Only the resolved display declaration's `id` and `label` leaves share the pair.
Other validated leaves keep their own values. Continue using `field_path` for
evidence, `value` for edits and the original scalar `resolution.display_text`
for layout matching. The label retains scientific markup.

An `enum_ref` supplies ordered `metadata.options` entries with `value` and
`label` on review and draft fields. Boolean choices keep JSON boolean values
and use the pack's `display.value_labels` when declared. These options do
not change field editability. Validated vocabulary objects such as genetic
sex still use their validator.

Taxon fields opt into `workspace_group_label: {key: taxon, label: species}`
in field metadata. This matches an exact identifier in the deployment's
`groups.yaml` and leaves unlisted identifiers unchanged. For disease
with/from genes, `workspace_label_context: {field: taxon, key: taxon, label: species}`
adds species to the displayed symbol. The gene validator supplies the symbol
and taxon, and the ontology validator supplies the ECO name. The disease
export adapter continues to send only identifiers for these lists. The
ECO name, gene symbol and taxon use `exported: false` so adding them to
review leaves the catalog for saved CSV and TSV layouts unchanged.

Validation is metadata-driven. Active validator bindings declare package-scoped
validator agents, under-development bindings are surfaced as informational
metadata, and required or export-blocking fields become readiness blockers
unless policy allows a curator override.

When adding or changing Alliance packs, update the matching contract tests under
`backend/tests/contract/alliance/domain_packs/` and fixture examples under
`backend/tests/fixtures/domain_packs/` or the pack's `fixtures/` directory.

The Gene Expression 0.7.0 release contract is documented in
`docs/developer/guides/GENE_EXPRESSION_0_7_0.md`. It records the pinned
`agr_curation_schema` commit, curator-guidance fixtures, validation/export
behavior, known limitations, and the tested non-Alliance domain-pack pattern.

Horizontal review-grid decisions are declared per object in
`metadata.workspace_display.review_policy`. The optional declaration supports
`{mode: all}`, `{mode: groups, decision_groups: [identity, annotation]}`, or
`{mode: fields, decision_fields: [label, description]}`. Group selections match
workspace group IDs; field selections match full envelope payload field paths.
Gene, GO, and generic record packs own their selections here. Other objects and
packages with no declaration show every projected field, including new fields.

The materializer carries the declaration in review-row `workspace_display`,
which the grid reads from the live materialized review row, so package policy
changes apply to existing sessions as well as new ones. The workspace waits for
all projected objects' live review rows before building the grid, showing loading
or error feedback when rows are unresolved (including revision refreshes).
Non-envelope candidates do not require review rows and show all fields.
The policy only selects
peer decision columns and preview-validation controls in the horizontal grid; it does not
remove supporting fields from the envelope or metadata projections. Invalid
explicit review declarations are errors, not an implicit show-all policy.

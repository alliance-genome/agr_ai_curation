# Configurable Curation Window Layout

Curators can configure which fields appear, their column order, and which
records are hidden in the Curation window by setting `curation_layout` on a
flow's **Curation Handoff** (`curation_handoff`) step.

When `curation_layout` is `null` or omitted, the Curation window keeps its
default behavior: all fields in default order, with clean supporting reference
rows on built-in domain packs that define primary curatable units (e.g.,
Disease, Allele, Phenotype) automatically separated into **Hidden records**
while any supporting row with a blocking validation issue stays visible. Generic
sessions and domain packs without `curatable_unit` definitions (e.g., Gene) keep
all extracted records visible.

## Scope and Rules

- **Supported extraction steps:** Both custom-profile extraction steps and
  built-in domain extraction steps (including custom clones using built-in
  domain output schemas) support `curation_layout`. Unprofiled free-form
  extractors (such as General PDF Extraction) keep their full view; naming an
  unsupported or non-extraction step in `curation_layout.sources` is rejected
  by flow validation.
- **Supporting reference rows on built-in steps:** On built-in domain packs
  that emit supporting reference rows alongside primary curatable units
  (e.g., Disease, Allele, Phenotype), plain flow/batch sessions (where
  `curation_layout` is `null` or omitted) and steps configured in a custom
  `curation_layout` both move clean supporting reference rows into **Hidden
  records** automatically while keeping any supporting row with a blocking
  validation issue visible. Clean hidden supporting reference rows remain
  eligible to supply reference links when visible primary annotations are
  submitted, and revalidation reveals or re-hides managed supporting rows as
  blocking findings appear or clear. When a flow defines a custom
  `curation_layout`, adapters and sibling steps omitted from
  `curation_layout.sources` remain untouched so explicit per-source layout
  configuration never alters other steps unexpectedly.
- **One layout per flow:** At most one `curation_handoff` node in a flow may
  define `curation_layout`.
- **No fallback on stale layouts:** If a named field or fixed-choice value is
  removed in a newer profile revision, flow validation, Agent Studio proposals,
  re-pinning, and pre-run execution checks (both chat and batch) reject the
  layout before extraction starts. Unrelated catalog changes (such as adding a
  new field) do not invalidate a saved layout.
- **Future runs only:** Changing a flow's `curation_layout` affects new review
  sessions created at handoff; earlier sessions retain their saved
  `workspace_layout`.
- **Display only:** Hide rules keep matching candidates `pending` and never
  accept, reject, or delete records. Supervisor review, revalidation,
  extraction inventory, and benchmark snapshots continue to include hidden
  records.

## Saved Flow Schema

`FlowNodeData.curation_layout` (`backend/src/schemas/flows.py`) holds a
`FlowCurationLayout`:

```json
{
  "sources": [
    {
      "source_node_id": "node_custom_extractor",
      "visible_fields": [
        "object.attribute.associated_item",
        "object.attribute.widget_names",
        "object.attribute.source"
      ],
      "hide_rules": [
        {
          "field": "object.attribute.widget_type",
          "values": ["Archived", "Experimental"]
        }
      ]
    }
  ]
}
```

- `visible_fields` stores ordered catalog `ref` values (`object.attribute.<key>`
  for custom profiles, or `object.pack.<type>.<path>` for built-in domain
  steps) to show after the pinned Object column, or `null` to show all fields
  for that source step.
- `hide_rules` lists exact-match hide rules for that source step. Matching
  compares scalar cell values (including declared `id_key`/`label_key` identity
  parts for resolved fields and boolean `value_labels` / `Yes`/`No`) with
  `strip().casefold()` on both sides. Empty, `null`, list, and object values
  never match, and unresolved fields never match raw unvalidated values. There
  is no substring ("contains") or regular-expression matching.

## Field Eligibility and Locking

`backend/src/lib/flows/curation_layout.py` annotates custom-profile and
packaged built-in field catalog entries with UI/validation flags:

- `curation_column_eligible`: `true` for top-level profile attributes (custom
  profiles) or deduplicated table-visible columns from primary object
  definitions (built-in domain packs; excludes `COMMON_FIELDS`, `REVIEW_FIELDS`,
  `rationale`, covered non-identity resolvable leaves, and `proposed_*`
  divergence fields).
- `curation_rule_eligible`: `true` for table-visible single-valued `string`,
  `enum`, and `boolean` fields (nested single-valued paths allowed on built-in
  steps; list-bracketed paths such as `phenotype_terms[0].curie` excluded).
- `curation_choices`: curator-facing choices for fixed-choice and boolean
  fields (using declared `display.value_labels` when present, or `["Yes", "No"]`
  for plain booleans).
- `curation_locked` and `curation_lock_reason`: on custom profiles, `true` when
  removing the column is disallowed — required non-nullable fields, fields read
  or written by a `ProfileValidatorMapping`, or top-level fields containing a
  required non-nullable nested part. Built-in domain steps have no hard column
  locks (relying on the pinned Object column and Needs-attention auto-return).

All five metadata keys are excluded from `catalog_fingerprint` in
`backend/src/lib/flows/export_fields.py` so existing file-output projection
plans never go stale.

## Flow Builder UI

- `NodePanel.tsx` renders `CurationLayoutEditor.tsx` and a "Need help with your
  layout? Chat with AI" action when `agent_id === "curation_handoff"`.
- `CurationLayoutEditor.tsx` shares field-catalog loading (`validateFlowDraft`),
  fixed-choice helpers, and list reordering helpers with `OutputFieldEditor.tsx`
  via `fieldCatalogUtils.ts`.
- Earlier custom-profile and built-in domain steps display a clean field table
  (`Show`, `Field`, `Order` — no `Format` column) and a plain-English
  "Hide rows when" (`Hide row if [Field] is:`) section (checkboxes for
  fixed-choice/boolean fields; chip input with exact-match guidance for text
  fields). Built-in steps with supporting reference rows include an explicit
  supporting-row hiding control so untouched sibling steps are never modified
  accidentally. Unprofiled free-form steps appear greyed out with an explanatory
  note.
- `useNodeDraft.ts`, `FlowBuilder/types.ts`, `FlowBuilder.tsx`,
  `draftRecoveryValidation.ts`, and `FlowProposalSummary.tsx` persist, recover,
  fingerprint, and summarize `curation_layout`.

## Agent Studio AI Chat

- **Capability contract:** `curation_handoff_layout` in
  `backend/src/lib/agent_studio/capability_catalog.py` exposes
  `FlowCurationLayout.model_json_schema()` for flow-context discovery.
- **Inspection tools (`backend/src/lib/agent_studio/flow_tools.py`):**
  - `get_current_flow_topology(section="curation_handoffs")` (and `section="all"`)
    lists `curation_handoff` steps, their saved `curation_layout`, and earlier
    control node IDs.
  - `get_current_flow_node(node_id)` reports `detail_availability.curation_layout`.
  - `get_current_flow_projection_plan(node_id, view="source_fields")` returns
    earlier source catalogs (including support flags, lock metadata, and enum
    choices) plus the current `curation_layout`. `view="complete_plan"` and
    `view="plan"` inspect the saved `curation_layout`.
- **Authoring:** `propose_flow_draft_update` accepts `curation_layout` in
  `update_step` operations and runs the same validator as the Flow Builder
  dialog.
- **Guide and prompt:** `studio_guide_core.md` (`flow_design`) and
  `prompt_builder.py` document the layout workflow, exact-match limits, and
  that `custom_instructions` on `curation_handoff` remain inactive.

## Handoff and Curation Window Behavior

- At handoff (`bootstrap_service.py`), each candidate is traced via
  `candidate.envelope_id -> DomainEnvelopeModel.source_extraction_result_id -> extraction_metadata["execution_context"]["step_id"]`
  to apply per-step hide rules once, marking matched candidates with
  `candidate_metadata["layout_hidden"] = true` and `layout_hidden_by`.
- Sessions persist `workspace_layout` (`{"columns": ["attributes.<key>", ...]}`)
  and `hidden_candidates`.
- Active progress counts, starting-record selection, validation summaries, and
  submission exclude hidden candidates. Curator mutation endpoints guard hidden
  candidates with HTTP 409.
- In the Curation window, hidden records appear in a collapsed read-only list
  below the grid, and any removed column temporarily returns with a "Needs
  attention" indicator while a visible record has a validation issue on that
  field.

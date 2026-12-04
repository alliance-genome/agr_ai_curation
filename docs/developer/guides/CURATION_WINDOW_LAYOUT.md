# Configurable Curation Window Layout

Curators can configure which fields appear, their column order, and which
records are hidden in the Curation window by setting `curation_layout` on a
flow's **Curation Handoff** (`curation_handoff`) step.

When `curation_layout` is `null` or omitted, the Curation window keeps its
default behavior (all records and all fields in profile order).

## Scope and Rules

- **Custom-profile extraction steps only:** Built-in extraction steps and
  unprofiled generic steps keep their full view. Naming a built-in or
  non-extraction step in `curation_layout.sources` is rejected by flow
  validation.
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

- `visible_fields` stores ordered catalog `ref` values (`object.attribute.<key>`)
  to show after the pinned Object column, or `null` to show all fields for that
  source step.
- `hide_rules` lists exact-match hide rules for that source step. Matching
  compares the curator-visible cell display value with `strip().casefold()` on
  both sides. Empty, `null`, list, and object values never match. There is no
  substring ("contains") or regular-expression matching.

## Field Eligibility and Locking

`backend/src/lib/flows/curation_layout.py` annotates custom-profile field
catalog entries with four UI/validation flags:

- `curation_column_eligible`: `true` for top-level profile attributes only
  (excludes nested paths, `COMMON_FIELDS`, `REVIEW_FIELDS`, and rationale).
- `curation_rule_eligible`: `true` for top-level `string` and `enum` fields
  only.
- `curation_locked` and `curation_lock_reason`: `true` when removing the column
  is disallowed — required non-nullable fields, fields read or written by a
  `ProfileValidatorMapping`, or top-level fields containing a required
  non-nullable nested part. Locked fields cannot be omitted from a non-null
  `visible_fields` list.

All four metadata keys are excluded from `catalog_fingerprint` in
`backend/src/lib/flows/export_fields.py` so existing file-output projection
plans never go stale.

## Flow Builder UI

- `NodePanel.tsx` renders `CurationLayoutEditor.tsx` and a "Need help with your
  layout? Chat with AI" action when `agent_id === "curation_handoff"`.
- `CurationLayoutEditor.tsx` shares field-catalog loading (`validateFlowDraft`),
  type labels, and list reordering helpers with `OutputFieldEditor.tsx` via
  `fieldCatalogUtils.ts`.
- Earlier custom-profile steps display an editable field table (with disabled,
  checked locked rows and up/down ordering) and a "Records to hide" section
  (checkboxes for fixed-choice fields; chip input with exact-match guidance for
  text fields). Earlier built-in steps appear greyed out with an explanatory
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

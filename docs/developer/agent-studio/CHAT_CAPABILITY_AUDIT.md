# Curator AI Chat capability audit

Tracking: ALL-1057 / KANBAN-1644. This records implemented capabilities and their verification boundaries. ALL-1056 separately owns guided flow creation, reliable Apply and readable flow proposals.

## Evidence standard

A capability needs a provider-visible tool, working dispatch, current authenticated context, meaningful results, and an editor or persistence path where applicable. Schema enums and prompt promises alone are insufficient. Test proposed changes against actual resulting fields and immutable revision pins. Explain saved configuration separately from unsaved drafts and observed execution results.

## Workshop action coverage

| Curator request or control | Existing runtime path | Audit status / remaining work |
| --- | --- | --- |
| Explain the agent's purpose and prompt | `refresh_workshop_prompt` main/group/metadata; `get_prompt` for templates | Existing bounded exact reads; test explanation uses current text |
| Rename, describe or change icon | `propose_workshop_draft_update`: set_name, set_description, set_icon | Existing typed edits, shared Save validation |
| Change the main instructions | set_instructions | Existing; preserve custom output and unrelated prompts |
| Change group instructions or restore inherited rules | set_group_instructions, reset_group_instructions, set_include_group_rules | Existing; check discovery and inherited access boundaries |
| Choose a model and reasoning level | search/detail catalog; select_model with reasoning | Existing; model options are catalog-backed, not hardcoded |
| Explain, add or remove a runtime tool | get_tool_inventory/get_tool_details; add_tool/remove_tool | Existing; template-owned mandatory tools remain protected |
| Request a tool the platform lacks | Workshop Tool Request dialog | Chat action opens the existing Tool Request dialog; requesting a tool does not install one |
| Choose/clear structured output | select_output/clear_output; exact authorized output catalog | Existing; canonical validation blocks incompatible tools/output |
| Name the item type and add extraction guidance | edit_profile set_basics/update_basics | Existing; profile description supplements extraction prompt |
| Add, rename, reorder or remove details | add/update/replace/remove/reorder field | Existing; resolve display names within their parent to stable keys |
| Change answer format, choices or instructions | update_field with value_schema/description | Existing; conversion must be explicit when it discards content |
| Always include a detail; allow an empty answer | update_field required/nullable | Existing separate flags; explain absence versus an empty value with concrete examples |
| Add or edit parts of one answer | field_path + add/update/reorder/remove field | Existing one-level object parts; no repeated answers or parts inside parts |
| See example data | inspect_workshop_profile preview | Existing; placeholders are not paper evidence |
| Discover a built-in or custom validator | inspect_workshop_profile validator_options; capability catalog | Existing authorized compatibility results and immutable custom pins |
| Attach/edit/remove validator on a particular part | set_mapping/remove_mapping | Existing canonical mapping path; targeted nested custom-validator tests exist; exact originating-step revision return implemented; deployed journey verification remains required |
| Explain a validator's purpose, inputs and limitations | capability detail; get_domain_pack_validation_plan; saved revision read | Distinguish structural conformance, semantic findings and submission readiness |
| Explain an actual validation failure | trace/evidence/domain review tools | Audit exact run access and scope; configuration alone cannot prove why a run failed |
| Reuse a saved structure | list_saved/saved_revision then select_output | Existing reauthorization of exact profile revision |
| Inspect saved agent versions and compare settings | new inspect_saved_studio_resource agent_revisions/agent_revision | Implemented typed service-backed read; includes the exact pinned custom structure and preserves revision/access arguments |
| List or inspect saved flows | new inspect_saved_studio_resource list_flows/flow | Implemented owner/active filters and bounded continuation; never loads editor |
| Inspect platform code while editing | search_codebase/read_source_file | Enabled across authoring tabs; source-only path policy excludes deployment/private files |
| Create from scratch or a template; clone an agent | Workshop start screen and draft.startDraft | request_workshop_action opens scratch/template/authorized clone drafts; no persistence until explicit Save |
| Open an existing custom agent from a flow | Page currently only exposes Agent browser from node panel | Chat action opens the owned custom agent with exact node/agent/revision origin; ambiguous repeated uses require a selected step |
| Save / Save As | Explicit existing dialogs and shared Save APIs | Chat action opens the existing Save / Save As dialog; explicit curator confirmation remains required |
| Inspect/restore historical version | Versions section and explicit restore dialog | Exact revision reads plus Chat navigation to Versions; restore remains an explicit UI action |
| Sharing and group restrictions | set_visibility/set_allowed_groups | Existing typed edits, inherited access floor and Save authorization |
| Manage/archive an agent | Explicit Manage/Delete controls | Chat opens Manage controls; archive/delete still requires the existing explicit UI confirmation |
| Return the saved agent to the same flow step | existing retarget_agent_revision backend operation | Review in Flow proposes retargeting only the originating node to the exact just-saved revision; later head changes fail closed; new/clone drafts propose adding a step |

## Curator question scenarios

| Example | Grounding and expected behavior |
| --- | --- |
| “What happens after the initial instructions?” | Read current topology and named nodes; explain connections and output branches without inventing steps |
| “Does this description change extraction?” | Read current draft and source/contract when needed; explain supplemental guidance in addition to agent and detail prompts |
| “Only change the supplier number instructions.” | Resolve the part within its parent; update description only; preserve keys, flags, sibling parts and validators |
| “Why is this required?” | Explain current required flag and prompt independently; show a concrete missing-value example; offer the requested edit |
| “Which validator should I use here?” | Discover compatible inputs and authorized built-in/custom options; explain limitations; no fabricated validation for an unsupported type |
| “Use my validator on catalog number, not supplier name.” | Map the exact part and custom revision; preview effects and preserve other mappings |
| “Why did this validator reject the value?” | Locate the authorized run and its actual findings/evidence; distinguish no result, skipped execution, structural errors and semantic findings |
| “Which agent version will this flow run?” | Read the flow's exact pin, then the authorized saved snapshot; do not substitute catalog head |
| “What changed since the version in this flow?” | Compare two exact authorized snapshots and explain prompt/tools/output/validator differences |
| “Make a copy so I can experiment.” | Open a clone draft, preserve provenance/access floor, and require explicit Save for the new agent |
| “Update this agent but leave the other flow alone.” | Save a new immutable revision and propose retargeting only the originating node; other pins stay intact |
| “I canceled—did anything save?” | Report actual Apply/Save state; never infer persistence from successful proposal generation |
| “How does the program decide this?” | Inspect deployed source when needed; describe behavior plainly and identify inference or unavailable evidence |
| “What does ‘Writing 38 records in 8 parallel batches’ mean, and why does my flow differ from my Studio test?” | Read guide topic `extraction_fanout` and the run's `extraction_fanout` timeline section; explain the plan, writers, check and save from observed counts; Studio tests run as one writer |
| “Why does this answer say ‘Checked once with 3 other records’? Did the validator check my record?” | Read guide topic `validator_inputs`; confirm the shared run from the trace or saved results; each record has its own copy of one exact-match answer, which is not a skipped check; offer Revalidate record when the curator wants a separate assessment |
| “Which record did the supervisor's decision D4 concern, and why?” | Read guide topic `review_history`; map the handle through that save call's applied list or the `review_decision_packet` fact; read the decision fact for the reason |

## Verification baseline (ALL-1057)

- Historical ALL-1057 baseline: 297 focused backend tests passed across tools, authenticated dispatch, source reads, saved resources, action reauthorization, nested field mappings, proposal validation and exact revision retargeting.
- Database inspection is typed, rejects arbitrary SQL/write actions, scopes saved flows to the authenticated owner, uses existing revision authorization, and runs inside a PostgreSQL read-only transaction.
- Source reads and search share a path boundary; regressions cover deployment files, private paths, symlinks and explicit search globs. Live testing exposed incorrect glob anchoring outside the repository cwd; both search modes now run from the source root, with four real-rg regressions. Saved revision inspection includes its authorized pinned profile so field questions do not require editor navigation.
- Chat actions are prepared without side effects, reauthorized on click and rejected when the draft, tab, source or saved revision changes. Lifecycle actions wait for Save/authoring/hydration and explicitly reset discarded drafts even for the same source.
- Focused frontend regressions cover readable proposals, Apply conflicts, action buttons, same-source resets, pending Save, tab changes during validation and exact-step return with repeated uses of the same agent.
- Live dev discovery: internal attachment export policy was removed by the browser but included in proposal fingerprints. The compiler now emits the same persistence form; both flag values fail the regression before the fix and pass afterward. Focused corrective backend gate: 133 passed.
- Live Workshop Save after a part-validator change exposed stale attachment identities on revision retarget. Explicit retargets now reconcile selections against the authorized new revision, preserve matching opt-outs, and hydrate new defaults. Other uses and ordinary validation remain strict; 135 focused backend tests passed, including profile changes and removal of all attachments.
- GPT-6 Astra medium pre-deploy review: ACCEPT after lifecycle fixes. Combined frontend/build/type results and deployed conversational evidence are recorded in the linked ticket/workpad; code review alone does not establish live acceptance.

## Deliberate UI boundaries

Chat can prepare edits, open existing controls and explain their effect. Applying a proposal changes the draft; Save persists it. Historical restore, destructive management and Save confirmation use their existing explicit UI controls. Inspection never silently loads or changes an editor. Runtime findings require accessible run evidence; saved configuration and source code alone cannot establish whether a validator ran or why it rejected a value.

## Dev usability refinements

Successful Flow and Workshop proposal Apply schedules one Chat follow-up after the updated draft renders. The follow-up captures current editor context and asks the agent to continue the discussed next step, or briefly confirm completion. Cancellation, validation failure, and failed Apply do not continue. A changed tab/session or another active send supersedes the pending follow-up. Apply still changes only the draft; Save remains explicit. The review button displays Preparing while the proposal response streams and Applying during the editor operation.

Workshop Start now promotes Custom data extraction. It selects an available template declaring unprofiled generic output, retains its tools/model settings, initializes a fresh profile-bound structure, and opens the item-type wizard. Help distinguishes custom records from standard Alliance structures. Support labels use installed extraction metadata and model/object/schema definition states; an active domain pack alone does not establish readiness.

AI Chat uses its own registered model selection: `AGENT_STUDIO_OPENAI_MODEL`
(default `gpt-6-astra`, which resolves via `config/models.yaml` `replaces` to `gpt-6.2-astra`) and `AGENT_STUDIO_REASONING_EFFORT` (default `medium`).
Backend restart applies changes. The shared extraction/routing default stays
independent. Astra uses Responses tool calling and catalog capability metadata
that disables temperature; unsupported reasoning levels fail configuration.
Prompt guidance follows OpenAI's [Astra migration and prompting guide](https://developers.openai.com/api/docs/guides/latest-model),
reviewed September 6, 2026, while retaining curator-controlled Apply/Save and
one-decision-at-a-time authoring.


Validated Flow/Workshop proposals terminate the SDK turn at curator review,
without requiring an extra model response. Invalid proposals remain repairable
within the same turn. This prevents a valid last-turn proposal from being lost
to the model-turn limit. Authorized capability details are returned whole under the shared model
context policy; explicit detail selections retain source hashes. Draft design should reuse existing settings and avoid fetching empty
prompts or runtime tool schemas that are irrelevant to the requested fields.


## Flow verification and trace correlation (0.9.8)

Verification can read all topology sections with `get_current_flow_topology(section="all")` and a saved export plan with `get_current_flow_projection_plan(node_id, view="complete_plan")`. Both return complete selected content under the shared context policy. Prefer these views over retrieving individual scalar fields. Consult the Output catalog only when the current flow metadata leaves output capability or placement uncertain. Direct-export output-node prompts do not execute; extraction prompts still do. Missing required evidence means verification is incomplete, never PASS. The existing `AGENT_STUDIO_OPENAI_MAX_TURNS` setting still governs the run.

Authoring and suggestion turns allocate 32-character lowercase hexadecimal trace IDs. An active Langfuse parent observation carries that ID, and propagated session/user attributes connect SDK child observations to the conversation. SDK metadata alone does not establish this relationship. Explicit Stop unwinds the trace scope before closing owned provider resources.

Supervisor extraction manifests include bounded canonical validator decisions, including targets omitted from the main object list. Copied findings are grouped by request; rejected writeback and open findings remain visible. A validator decision does not establish accepted writeback, annotation readiness or export readiness. Omitted details must be inspected before making claims about them.

### Saved custom-agent inspection and stale export guidance (0.9.8)

`inspect_saved_studio_resource` reads exact revision sections (`instructions`, `prompt_manifest`, `tools`,
`group_prompts`, `output_profile`, `settings`, or `all`). `group_id` selects one saved
prompt group. Full prompt verification reads `prompt_manifest`, including frozen
core/static/generated and base layers, plus applicable saved group layers;
`instructions` alone is only editable text. Selected sections are returned whole.
Explicit detail selections retain source hashes and reauthorize every read;
a changed hash or revoked access fails explicitly. `all` reads preserve their
structured fields. Built-in prompt/inventory tools
must not be used to infer a custom agent's pinned settings.

For stale selected-field export layouts, both validation and AI guidance name the
actual **Choose output fields** button on the file output step, followed by confirming
fields and saving the flow. Other 422 causes still require their own validation evidence.

### Run inspection and notification confirmations (0.9.8)

Trace tools are exposed on all Studio tabs without requiring a preselected trace. The existing trusted caller headers and TraceReview ownership enforcement remain authoritative. A flow Run ID from the completion card resolves through `inspect_saved_studio_resource(action="flow_run_traces", flow_run_id=...)`, which reads only the caller's nondeleted durable chat run records and pages distinct trace IDs using the existing tool page setting. This differs from `search_traces(run_id=...)`, which searches Langfuse metadata. Neither a metadata label nor current editor instructions prove which prompt ran: inspect the recorded model input.

`report_tool_failure` uses Sentry only and returns `capture_status` plus `sentry_capture_queued`. The success/error audit status describes local capture acceptance, not ingestion or notification; `notification_submitted` remains false because delivery is not verified. There is no SNS fallback or tool-failure feature flag. Suggestion delivery is separate and retains its SNS `delivery_status`, notification and suggestion references. Neither local capture nor notification-service acceptance proves inbox receipt or developer review.

Chronological TraceReview payload inventory normalizes SDK datetime timestamps alongside string timestamps, including the trace's own input/output payloads.

### Saved extraction details and evidence (0.9.8)

Main chat uses `inspect_results(action="details", object_ref=...)` to browse
saved generic/custom attributes. The first page lists attribute keys; `field_path`
opens a child value or nested part, and `cursor` continues lists or long text.
These reads preserve null, false, zero, and text whitespace. They retain the
existing result authorization boundary and cannot expose another domain pack's
unapproved fields or internal metadata. Compact manifests remain summaries;
reading missing detail is not a reason to invoke extraction again.

Evidence inspection resolves object references against both native envelope
metadata and the canonical `metadata.extraction_metadata.evidence_records`
inventory. Only the requested object's evidence is returned. A reference without
available evidence text produces an explicit `evidence_unavailable` result with
any available evidence preserved, plus a sanitized Sentry incident. Empty evidence
for an object without references is a valid result, not an incident.

TraceReview server/transport failures and enabled notification delivery failures
also use explicit runtime Sentry capture. Disabled notification channels and
ordinary 400/403/404 responses do not trigger these incidents. Diagnostic capture
contains failure categories/counts rather than paper text, prompts, credentials,
or notification bodies.

## Release 0.12.0 updates

- **Exact section-name reading and cursor recovery:** `read_section` and `read_subsection` return whole sections as numbered sentences usable directly with `record_evidence`, requiring exact outline section names and optional `file` disambiguation; `read_chunk` returns the paper's valid index range (`invalid_result_cursor`) for negative or past-the-end `chunk_index` instead of ending the run.
- **Paper files, supplements, and `files_read`:** Added the on-demand `paper_files_and_supplements` Alliance Studio guide topic, exposed `files_read` in `get_trace_summary` and documented `files_read` and `dropped_evidence` across `get_trace_summary` and `get_extraction_timeline`, updated `record_evidence` guidance for single-file calls and page-less converted text, and updated `review_history` and `validator_inputs` for `file_name` and field-scoped validator quote routing.
- **Validator-step refusal parity:** Attachment-only validators and custom validator clones are refused as standalone flow steps across open, save, and run.
- **Group-scoped diagnostics and dynamic tool limits:** `get_prompt`, `get_tool_inventory`, `get_tool_details`, and `get_domain_pack_validation_plan` enforce `allowed_group_ids` scoping, and `list_domain_envelopes`, `get_flow_templates`, and `get_available_agents` read their `limit` schema defaults and ceilings from environment configuration.

## Release 0.13.0 updates

- **`inspect_saved_studio_resource` batch inspection:** Added owner-scoped `recent_batches` (cursor-paged saved batch summaries with `skipped_documents` and status counts) and `batch` (`batch_id`, bounded per-paper rows with `selected_file_ids`, `selected_file_names`, persisted `files_read`, `skip_reason`, and redacted `error_message`, including `SKIPPED` papers with no trace).
- **`get_trace_summary` reading scope and whole-trace tool rollup:** Surfaced `reading_scope`, `selected_file_ids`, `files_read`, and whole-trace `tool_calls_rollup` (counts by agent/validator and tool, plus failed/rejected calls with `call_id`s, bounded by `TRACE_REVIEW_TOOL_ROLLUP_GROUP_LIMIT`), routed through call-time endpoint timeout and Sentry reporting.
- **`get_tool_calls_summary` narrowing filters and pool wait timing:** Added optional `tool_name`, `agent`, and `status` (`failed`, `rejected`, `failed_or_rejected`, `error`, `completed`) filters with strict argument validation and worker-pool wait timing in summaries.
- **`get_chat_conversation` reading selection metadata:** Included reconciled active Reading selection fields (`reading_customized`, `reading_document_id`, `reading_file_ids`) and excluded hidden `reading_changed` and `application-event` rows alongside compaction rows.
- **Configurable Curation window layout (`curation_layout`):** Added `curation_handoffs` topology inspection in `get_current_flow_topology`, extended `get_current_flow_projection_plan` (`complete_plan` and `source_fields`) with `curation_layout` and per-field eligibility metadata (`curation_column_eligible`, `curation_rule_eligible`, `curation_locked`, `enum_values`, `curation_layout_supported`), added `update_step.curation_layout` authoring in `propose_flow_draft_update`, and published the `curation_handoff_layout` output contract record in `search_studio_capabilities`.

## Release 0.14.0 updates

- **Stable prompt instructions across tab switches:** Moved per-tab, current-draft, and user-identity context from the top-level system prompt into latest-turn developer context via `StablePromptAgent` so OpenAI prompt caching stays warm across Studio tab switches.
- **Fail-closed `ToolPolicy` authorization:** Studio callable tools (tool discovery, invocation, agent binding resolution, and forced direct `submit_prompt_suggestion` / `refresh_workshop_prompt` paths) now deny any tool lacking a current `ToolPolicy` row; all registered Studio tools are backfilled via migration and `tool_policy_defaults.yaml`.
- **Pinned custom-validator tool-access verification:** `inspect_workshop_profile(action="validator_options")` verifies `authorized_revision_tool_ids` and `forbidden_tools_on_validator` for each pinned custom validator revision, marking ineligible revisions `available=False` with `unavailable_reason="Validator tools are unavailable"`, while preserving packaged binding IDs containing `--custom--`.
- **Strict `search_traces` ISO 8601 timestamp validation:** TraceReview validates `from_timestamp` and `to_timestamp` strictly as ISO 8601 (`HTTP 400`), separating invalid timestamps from Langfuse `502`/`503` outages.
- **Hidden built-in validator model (`gpt-6.1-terra`) and clone/template fallback:** Built-in validation and lookup agents run on `gpt-6.1-terra` (`curator_visible: false`, `medium` default and `high` for `experimental_condition_validation`); cloning or starting a Workshop draft from a built-in validator maps it to the curator-selectable default (`gpt-6.2-sol`) while preserving supported template reasoning, and explicit selection of `gpt-6.1-terra` on a custom agent is rejected.
- **`inspect_saved_studio_resource` batch curation-handoff fields:** Surfaced `send_to_curation` on `recent_batches` and `batch` summaries and sanitized `curation_handoff` (`status`, `reason`, `error_code` extracted safely from `BatchDocument.review_details`) on per-paper `batch` rows so Studio can diagnose Batch → Review & Curate opt-in and skip/failure outcomes.

## Release 0.14.1 updates

- **Validation prefetch provenance (`prefetched_lookups`):** TraceReview's compact-validator analysis (`get_trace_view(view_name="tool_calls", section="tool_calls")`) now indexes invocation-scoped top-level `prefetched_lookups` from validator `GENERATION` model-call inputs and tags matched reference sources in `compact_validation[].references[].sources[]` with `source_kind: "prefetch"` and (when available) `source_observation_id`; updated Studio guide topics `validator_inputs` and `domain_envelopes` so AI Chat explains 1-turn pre-seeded validator runs (`VALIDATION_PREFETCH_ENABLED`) without misdiagnosing zero live lookup tool calls as skipped database checks.

## Release 0.15.0 updates

- **Built-in Curation window layouts (`ALL-1481` / `#1402`):** Extended `get_current_flow_projection_plan` (`source_fields`), `capability_catalog.py`, `curation_handoff/docs.yaml`, and `studio_guide_core.md` (`flow_design`) so built-in domain extractors and custom clones using built-in output schemas support `curation_layout` (`visible_fields`, automatic clean supporting-row hiding, and exact-match `hide_rules` with `curation_choices`).
- **Requested-identifier verification metadata (`ALL-1307` / `#1397`):** Updated `finalize_and_save` tool catalog documentation (`catalog_service.py`) and built-in formatter prompts for `requested_identifier_refs` verification in rendered export cells (required on guided file exports, `[]` when no identifiers are requested; optional on fixed `selected_fields` layouts).
- **Review & Curate UX, pickers, conflict isolation, and evidence/submission guards (`ALL-1932` / `KANBAN-2327`):** Updated on-demand Studio guide topics `review_history`, `flow_design`, and `domain_workflows` (zero always-sent prompt budget growth; core kept project-agnostic) to cover coupled label + ID cell display with configurable **Show ID badges**, column sorting/filtering (keyboard accept/reject exclusion, **Clear filters** / **Clear column filters** / **Clear all**, and session-wide **Accept all validated** excluding only `curation_layout`-hidden records), searchable static/CV/typeahead pickers and verified-pick finding settlement (`ALL-1916`–`ALL-1920`), resilient validation-history polling and manual-creation refresh separation (`ALL-1924`, `ALL-1928`), per-field `409` conflict isolation with submission/page-leave guards and explicit **Keep my value** / **Discard my edit** / **Retry refresh** controls (`ALL-1923`), shared-evidence single-field replacement rejection (`ALL-1926`), CSV/TSV flow evidence `file_id`/`file_name`/`source_span_ids`/`source_fragments` provenance (`ALL-1925`), and ABC direct-submission per-MOD source configuration (`#1398`) plus relink/edit/409 confirmation invalidation requiring **Re-check** (`ALL-1922`).

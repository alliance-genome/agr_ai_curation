# Agent Studio readiness for v0.15.0

**Phase 0 Gate 2 is open.** ALL-1932 / KANBAN-2327 covers the changes after
v0.14.1 (`44f85c980`). This survey ends at `98af975a8`, before the release
candidate is final. The v0.14.1 ledger (ALL-1913) records successful dev and
production checks of validation prefetch. Those checks apply only to v0.14.1.

**Release blocker.** The A-Team must resolve [SCRUM-7129](https://agr-jira.atlassian.net/browse/SCRUM-7129)
for Cognito machine-to-machine access to Curation API autocomplete, or Chris
must explicitly waive it before release. Neither resolution nor a waiver is
recorded here. A successful local guide test cannot establish service access.

## Changes since v0.14.1

The 19 rows follow `git log --reverse --format='%h %s' --abbrev=9 44f85c980..98af975a8`.
“Updated” refers to this branch. “Covered” identifies behavior already reflected
in the surveyed source.

| Commit | PR and issue | Curator question or effect | Studio disposition |
| --- | --- | --- | --- |
| `c7716c21d` | #1394 ALL-1887 | What does the ABC confirmation show? | Updated `domain_workflows` with reference, tag, MOD, verdict and note from the topic tag adapter. |
| `5b86b94d0` | #1395 ALL-1896 | Can I upload locally without ABC access? | Updated `paper_files_and_supplements` to separate local upload, machine reading and curator-authorized writes. |
| `7aad76aba` | #1396 ALL-593 | Notification widths and configurable history titles and feedback previews. | No guide change. Display limits do not change the history or feedback tool contract. |
| `acecc9b23` | #1397 ALL-1307 | Why did a file fail to retain an ID? | Updated `output_values_and_columns` with the guided formatter argument, source binding and rendered cell checks. |
| `c84e09ec4` | #1398 ALL-1909 | Who sets the ABC tag source? | Updated `domain_workflows`. The deployment maps sources by MOD for validation. |
| `3620c5506` | #1399 ALL-1914 | Bedrock reranker connection and retry settings. | No Studio change. Transport tuning leaves document tools unchanged. |
| `9a9488e14` | #1400 ALL-1915 | Does a paired label and ID change my saved export? | Updated `review_history` and review-row tool help. Display pairs and static options belong to the review projection. |
| `1b461125a` | #1401 ALL-1917 | Does a verified choice clear all findings? | Updated `review_history` with scope, save verification and separate readiness checks. |
| `4361afa60` | #1402 ALL-1481 | Can I hide columns or supporting rows on a built-in step? | Covered by flow tools. Clarified `flow_design` locks, supporting links and revalidation. Added curator steps. |
| `389302cae` | #1403 ALL-1916 | Where did my row go after filtering? | Updated `review_history` and curator help on sorting, column filters and fixed choices. |
| `a5f00edf5` | #1404 ALL-1918 | Why do allowed disease relations vary? | Updated `domain_workflows` and `review_history` with row-scoped vocabulary choices. |
| `580c49999` | #1405 ALL-1919 | Why does ontology search show a warning or no results? | Updated picker guidance for provider and taxon scope, obsolete values and service failures. Live access remains unverified. |
| `d0b555974` | #1406 ALL-1925 | Which supplement supplied a quote? | Updated `output_values_and_columns` and flow help on file, span and fragment columns in evidence CSV/TSV. |
| `38c81f1f0` | #1407 ALL-1926 | Why was evidence replacement refused? | Updated `review_history` with the `shared_evidence` conflict and separate addition. |
| `acbf7bd11` | #1408 ALL-1929 | Disposable database profiling of concurrent status reads. | No Studio change. Investigation only. |
| `a0412dbe0` | #1409 ALL-1930 | Synthetic history and evidence cost replay. | No Studio change. No runtime or turn budget changed. |
| `4208f6729` | #1410 ALL-1922 | Can I submit after relinking the paper? | Updated `domain_workflows` with Re-check and renewed confirmation. Covered in Available Agents. |
| `39773b928` | #1411 ALL-1921 | Optional worker shutdown on isolated APIs. | No Studio change. Workspace workers remain enabled by default. |
| `98af975a8` | #1412 ALL-1924 | Did reopening Details or retrying refresh start another round? | Updated `review_history` with same-round polling, save and refresh behavior. Covered in curator validation history. |

## Tool inventory and guide coverage

No Studio callable was added or removed in the surveyed range. The existing
tools cover these changes without new write access.

| Surface | What to inspect |
| --- | --- |
| `search_studio_capabilities`, `get_current_flow_projection_plan` and `propose_flow_draft_update` | `curation_handoff_layout` and `source_fields` expose supported sources, field refs, choices and locks. Proposals use the existing layout validator. |
| `get_domain_envelope_review_rows` | Revision-pinned pages carry field labels, identifiers, fixed options and row metadata for `cv_picker_paths` and `typeahead_picker_paths` where present. Updated tool description. No live picker search or save through Studio. |
| `get_tool_details` | The catalog describes `requested_identifier_refs` for the formatter's `finalize_and_save`. Studio does not execute the formatter when inspecting a flow. |
| `read_studio_guide` | Updated the three core topics `flow_design`, `output_values_and_columns` and `review_history` and the Alliance topics `domain_workflows`, `inspection_tools` and `paper_files_and_supplements`. The core package prompt and guide reader are unchanged. |

The focused backend run passed 102 tests, including full reads of all 11 core
topics and all 21 combined Alliance topics, discovery, prompt budgets, tool
dispatch and paging. These checks establish what Studio receives. They cannot
assess a live answer.

## Checks still required

- [ ] **Freeze the range.** Record the merge or explicit scope decision for
  ALL-1920 (#1413, entity and reference search), ALL-1923 (competing autosaves)
  and ALL-1928 (row reuse). None is included at `98af975a8`. Survey every
  subsequent commit through the final candidate, including this update.
- [ ] **Whole-guide pass.** At that SHA, reread both package prompts and every
  core topic against the installed tools, bindings, system agent docs, saved
  resource reader, configured defaults, curator guides and
  [capability audit](../../agent-studio/CHAT_CAPABILITY_AUDIT.md). Reconcile
  contradictions and rerun the focused checks. Record the SHA and findings.
- [ ] **Live dev Studio.** After deployment and a successful evidence preflight,
  run the conversations below. Record build, tab, trace reference, tools used,
  observed answer and discrepancies in ALL-1932. No live run has been verified.
- [ ] **Release authorization.** Record SCRUM-7129 resolution or Chris's explicit
  waiver with a link to the decision.
- [ ] **Live production Studio.** Repeat the read-only checks on the deployed
  release using authorized access. Record production evidence separately in
  ALL-1932. No production result is recorded for this version.

| Live request | Expected evidence |
| --- | --- |
| In Flows, ask why a supporting reference disappeared and whether the export still has its ID. | Inspect the actual handoff and output plans. Distinguish hidden references, column filters, saved file columns and guided ID retention. |
| In Agents, ask about the choices and saved identity on an accessible review row. | Inspect the correct revision and picker scope. Distinguish a verified choice, other blockers and actual autocomplete availability. Record service errors separately. |
| Ask whether a relinked topic tag can be sent and whether a refresh repeated validation. | Explain Re-check, confirmation and receipt status separately from review polling. Do not send a tag or start a review round. |

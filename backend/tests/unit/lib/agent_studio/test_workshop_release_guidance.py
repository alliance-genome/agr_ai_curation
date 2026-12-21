"""ALL-1297: searchable, bounded guidance for representative curator requests.

These tests validate the assistant's supplied guidance, not a model's obedience.
Canonical proposal behavior is exercised in test_execution_revisions.
"""
from pathlib import Path

import pytest

from src.lib.agent_studio.studio_guide import prepare_studio_prompt_template, read_studio_guide


ROOT = Path(__file__).resolve().parents[5]


@pytest.mark.parametrize("query,topic,requirements", [
    ("split", "output_values_and_columns", ["header_template", "{n}", "NOT JSON", "never extra rows", "not permission to discard"]),
    ("UNRESOLVED", "output_values_and_columns", ["paper wording is a separate", "An open finding never changes a cell", "declared label path"]),
    ("inspect_results", "bounded_results_and_contracts", ["NOT a callable Studio tool", "get_domain_envelope_state", "next_request/next_call", "not a free run"]),
    ("ca_", "bounded_results_and_contracts", ["exact revision", "output_profile", "prompt_manifest", "Do not invent a Studio get_agent_contract"]),
    ("namespace", "tool_discovery_and_limits", ["studio_saved_work", "flow_authoring", "different catalogs", "do not grant permission"]),
    ("reasoning", "tool_discovery_and_limits", ["reasoning_options/defaults", "pinned revision", "INCOMPLETE", "never PASS"]),
    ("phenotype_terms", "domain_workflows", ["complete declared phenotype_terms", "not the primary display label", "under development", "not a phenotype extraction or an automatic"]),
    ("perturbation", "domain_workflows", ["measured changes after perturbation", "Rescue-only", "reagent, specimen and allele validation remain under development"]),
    ("parallel batches", "extraction_fanout", ["Never assume it is on", "submit_extraction_plan (shown as Plan Records)", "Agent Studio test runs", "run as one writer", "writers get only read_chunk, search_document, record_evidence and the stage tool", "extraction_plan_missing", "writer_completed", "not judgments about the records", "several model-call inputs"]),
    ("Plan Records", "extraction_fanout", ["code never matches labels or merges records", "a planning miss, a writing miss and a check miss", "(binding metadata builder_catalog) is told to call it before reading", "plan only records that answer the request under its instructions and to leave contrasts and exclusions", "code never checks plan labels for it"]),
    ("Checked once", "validator_inputs", ['"Checked once with N other records that had the same value and evidence."', "where N counts the other records", "the same evidence records with the same IDs, quotes and locations", "(a different entity label or different spans) has different IDs and runs separately", "Nothing is matched by similarity", "without any check being skipped", "Revalidate record"]),
    ("custom validator prompt", "validator_inputs", ["The saved validation request keeps every evidence record whole", "receives selected_inputs exactly as saved", "keeps its evidence_record_id, verified_quote and field_path", "In that evidence list, chunk and span locators", "get_trace_payload", "never to span IDs, source fragments or revision bookkeeping", "evidence_record_ids"]),
    ("review packet", "review_history", ["read_review_packet", "review_decision_packet fact", "not a decision", "its applied list gives each handle's decision_unit_id and target_id", "Decision facts keep their usual shape", "under an R handle, which links between records also use", "reads a fresh packet", "decide_record_retirement", "under additional_fields", "A waiting item has no handle", "its codes give the reason", "accepts only acknowledge_failure", "clears that attempt's blocker", "not a scientific verdict", "the answer or source that selection chose", "earlier_decisions per component", "the error names both", "same_quote_as"]),
])
def test_curator_question_finds_complete_relevant_guidance(monkeypatch, query, topic, requirements):
    template = (ROOT / "packages/alliance/config/agent_studio_system_prompt.md").read_text()
    index = read_studio_guide(template=template, render_diagnostic_tools=str, query=query)
    assert topic in {item["topic"] for item in index["topics"]}
    arguments = {"topic": topic}
    chunks = []
    while True:
        result = read_studio_guide(template=template, render_diagnostic_tools=str, **arguments)
        assert result["success"] and result["complete"]
        chunks.append(result["content"])
        if result["complete"]:
            assert not result["next_call"]
            break
        arguments = result["next_call"]["arguments"]
    content = "".join(chunks)
    for requirement in requirements:
        assert requirement in content
    always_sent, _ = prepare_studio_prompt_template(template)
    assert content not in always_sent


def test_extraction_guidance_has_no_lookup_helper_exception():
    template = (ROOT / "packages/alliance/config/agent_studio_system_prompt.md").read_text()
    assert "Only an explicit fixed `extraction_mapping`" in template
    assert "agr_species_context_lookup" in template
    assert "Domain-pack-declared extractor helper tools may provide" not in template
    assert "For current 0.7.x" not in template
    assert 'record_evidence(selections=[{"chunk_index": 0, "span_index": 0}])' in template


def test_curator_domain_docs_match_shipped_scope():
    import yaml

    docs = {name: yaml.safe_load((ROOT / f"packages/alliance/agents/{name}/docs.yaml").read_text())
            for name in ("gene_expression", "phenotype_extractor", "disease_extractor")}
    ge = str(docs["gene_expression"])
    phenotype = str(docs["phenotype_extractor"])
    disease = str(docs["disease_extractor"])
    assert "only wild-type patterns" not in ge
    assert "Measured expression changes after perturbation" in ge
    assert "reagent, specimen and allele validation remain under development" in ge
    assert "subject and reference resolution remain under development" in phenotype
    assert "complete term list" in phenotype
    assert "contributes_to" not in disease
    assert "subject validation routes separately" in disease


def test_context_guide_explains_a_skipped_token_count():
    template = (ROOT / "packages/alliance/config/agent_studio_system_prompt.md").read_text()
    guide = read_studio_guide(template=template, render_diagnostic_tools=str, topic="token_budget")["content"]
    assert "The estimate is advisory; request admission uses the provider's token count." not in guide
    for phrase in ("count_skipped=true", "request_bytes", "an empty `input_tokens_before`",
                   "A skipped count is not missing data.", "less a configured safety margin",
                   "the input limit (capacity minus that margin)", "`input_capacity` and `input_limit`"):
        assert phrase in guide


@pytest.mark.parametrize("package", ["core", "alliance"])
def test_extraction_fanout_guide_is_available_on_demand_for_each_package(package):
    template = (ROOT / f"packages/{package}/config/agent_studio_system_prompt.md").read_text()
    always_sent, topics = prepare_studio_prompt_template(template)
    assert "extraction_fanout" in {topic.topic_id for topic in topics}
    result = read_studio_guide(template=template, render_diagnostic_tools=str, topic="extraction_fanout")
    assert result["success"] and result["complete"]
    assert result["content"] not in always_sent
    assert "extraction_fanout" in {
        item["topic"] for item in read_studio_guide(
            template=template, render_diagnostic_tools=str, query="extraction_plan_missing",
        )["topics"]
    }


def test_trace_workflow_points_fanout_runs_to_the_fanout_guide():
    template = (ROOT / "packages/alliance/config/agent_studio_system_prompt.md").read_text()
    workflow = read_studio_guide(template=template, render_diagnostic_tools=str, topic="trace_investigation")
    assert "read studio guide topic `extraction_fanout`" in workflow["content"]


def test_fanout_guide_says_evidence_review_and_completion_are_skipped_by_instruction():
    template = (ROOT / "packages/alliance/config/agent_studio_system_prompt.md").read_text()
    guide = read_studio_guide(template=template, render_diagnostic_tools=str, topic="extraction_fanout")["content"]
    assert "recording evidence from the chunks it already read" in guide
    assert "extraction-completion steps are skipped by instruction, not blocked" in guide
    assert "The planner and the check pass still have those tools; writers do not." in guide
    assert "is not told to skip those steps" in guide
    assert "steps are replaced" not in guide
    assert "the planner's staging turn, the writers and the check pass" in guide
    assert "reach the planner and the check pass, not the writers" not in guide


@pytest.mark.parametrize("package", ["core", "alliance"])
def test_review_history_is_available_on_demand_for_each_package(package):
    template = (ROOT / f"packages/{package}/config/agent_studio_system_prompt.md").read_text()
    always_sent, topics = prepare_studio_prompt_template(template)
    assert "review_history" in {topic.topic_id for topic in topics}
    result = read_studio_guide(
        template=template, render_diagnostic_tools=str, topic="review_history",
    )
    assert result["success"] and result["complete"]
    assert result["content"] not in always_sent
    assert "review_history" in {
        item["topic"] for item in read_studio_guide(
            template=template, render_diagnostic_tools=str, query="revalidation",
        )["topics"]
    }


def _alliance_guide(topic):
    template = (ROOT / "packages/alliance/config/agent_studio_system_prompt.md").read_text()
    result = read_studio_guide(template=template, render_diagnostic_tools=str, topic=topic)
    assert result["success"] and result["complete"]
    always_sent, _ = prepare_studio_prompt_template(template)
    assert result["content"] not in always_sent
    return result["content"]


def test_fanout_guide_says_in_category_controls_are_planned():
    guide = _alliance_guide("extraction_fanout")
    assert "an item inside the requested category is planned even when the paper uses it as a control" in guide


def test_extraction_guidance_keeps_contrasts_in_the_written_answer():
    guide = _alliance_guide("domain_envelopes")
    for phrase in (
        "Records answer the curator's question.",
        "even when the paper uses it as a control",
        "items whose membership in the category the paper does not establish go in its written answer (its final explanation, with any uncertainty), not as records",
        "unless the curator asks for those items themselves",
        "and so does the fan-out planning step, under the agent's own instructions (guide topic extraction_fanout)",
        "read the extractor's final explanation in the trace before calling it an extraction miss",
        "keeps the prompt it was saved with",
        "only their fan-out planning step does",
    ):
        assert phrase in guide
    assert "Controls, wild-type strains, look-alikes" not in guide


def test_review_guidance_explains_retiring_and_restoring_out_of_scope_records():
    guide = _alliance_guide("review_history")
    for phrase in (
        "a record must be shown in the paper to answer the curator's question",
        "each record ends accepted, retired or left pending",
        "A reviewer retirement can remove a validated record too",
        "the reviewer cannot retire the records the curator asked to re-review, either itself or by approving",
        "Retirement is not deletion",
        "has no extractor recommendation",
        "Restore for review, with the curator's reason",
    ):
        assert phrase in guide
    assert "finding no support is still not evidence against them" not in guide
    assert guide.count("a reject only records an opinion and leaves the record pending") == 1


def test_review_guidance_explains_rechecks_and_how_review_ends():
    guide = _alliance_guide("review_history")
    for phrase in (
        "one targeted re-check per review round",
        "a round the curator requests (Revalidate record or all records) gives each record a fresh one",
        "whether one is left (follow_up_available)",
        "Saved results and history are retained.",
        "it needs a curator's decision (including a curator's pending decision), it could not be checked (an acknowledged validation failure), the reviewer did not accept it, or the reviewer did not decide it",
        '"no re-check left for N records"',
        "removing 2 records that don't answer the question",
        "Review stops starting new runs once no review action could change the remaining records",
        'A "Review paused: ..." notice means an operational stop with no pending list',
        "a cancelled, expired or superseded run, an uncertain execution, a retired document or an unsupported state",
        "a curator's own reject, defer or acknowledged failure in the round stops reviewer runs for that record",
        'named "the extraction as a whole"',
        "a re-check also needs a saved extraction agent that supports re-checks and the record's original extraction",
        "In AI Chat only, on the turn a removal happened, the notes also name each record the review retired, "
        "with its saved reason, and the current record count",
        "\"Review removed 1 record that doesn't answer the question: Crb-GFP (",
        'this line can sit beside a "Review paused: ..." notice',
        "the supervisor receives the accepted, pending and retired-in-this-review counts and the list of records "
        "this review retired",
    ):
        assert phrase in guide
    assert "a time or spending limit" not in guide


def test_review_guidance_describes_strict_skip_and_shadow_quick_check_modes():
    guide = _alliance_guide("review_history")
    for phrase in (
        "Quick check beside review: the server setting VALIDATION_REVIEW_QUICK_CHECK_MODE supports strict_skip (default), shadow, and off, and VALIDATION_REVIEW_QUICK_CHECK_PROVIDER selects openai (gpt-6-luna, default) or gemini (gemini-decision-2)",
        "with the records in forward and in reversed order",
        "question set v6-shadow",
        "TraceReview groups these events under review_quick_check",
        "In strict_skip mode (trace event review_quick_check.strict_skip)",
        "actor validation_review.quick_check:<model>",
        "never auto-removed and stay for the supervisor reviewer",
        "In shadow mode (trace event review_quick_check.shadow), it is logging only: the supervisor still reviews every record",
        "never present shadow probabilities or would-be routes as review decisions",
        "With the setting off there is no such event",
    ):
        assert phrase in guide
    workflow = _alliance_guide("trace_investigation")
    assert (
        "A `review_quick_check.shadow` event is logging only, while `review_quick_check.strict_skip` "
        "actively auto-accepts eligible records before supervisor review; read studio guide topic `review_history` before mentioning either."
    ) in workflow


def test_review_guidance_attributes_each_retirement_from_the_stored_origin():
    guide = _alliance_guide("review_history")
    for phrase in (
        "Which path retired a record is recorded; state it from the record, never assume it.",
        'the record_retirement_decision fact has origin "review" when the reviewer retired the record itself',
        'origin "extractor_recommendation" when the extraction agent proposed retirement and the reviewer answered with decide_record_retirement',
        'only decision "approve" retires the record',
        "A fact with no origin was saved before this release and follows the extractor path.",
        "a retire decision in record_validation_review is the reviewer's own retirement; a targeted re-check that came before it is not a retirement recommendation",
    ):
        assert phrase in guide


def test_prompt_playbook_leads_with_the_saved_prompt_of_a_copied_agent():
    guide = _alliance_guide("prompt_playbook")
    assert "say first that it keeps the prompt it was saved with" in guide
    assert "a later release's change to the packaged prompt does not reach it" in guide


def test_review_guidance_explains_refused_retires_restores_and_the_system_error_pause():
    guide = _alliance_guide("review_history")
    for phrase in (
        "the refusal names the referring record by its label and target ID",
        "the reviewer must retire the records that refer to it in the same save, or keep it",
        "to approve an extraction agent's recommendation, it first retires the referring records itself",
        'which is still removed from the results; restore that record first',
        "the refused restore changes nothing, and both records keep their saved values and history",
        "Restoring a parent brings back the supporting records removed with it in that action.",
        '"Review paused: a system error stopped a save before it changed anything, and it was reported. Saved results and history are retained."',
        "that save changed nothing, the error was reported to the maintainers automatically",
        "does not offer Continue existing round for it",
    ):
        assert phrase in guide


def test_paper_files_and_supplements_guide_is_alliance_scoped_and_on_demand():
    core_template = (ROOT / "packages/core/config/agent_studio_system_prompt.md").read_text()
    _core_always_sent, core_topics = prepare_studio_prompt_template(core_template)
    assert "paper_files_and_supplements" not in {topic.topic_id for topic in core_topics}
    assert all("ABC Literature" not in topic.content for topic in core_topics)
    assert all("AGRKB" not in topic.content for topic in core_topics)

    template = (ROOT / "packages/alliance/config/agent_studio_system_prompt.md").read_text()
    always_sent, topics = prepare_studio_prompt_template(template)
    assert "paper_files_and_supplements" in {topic.topic_id for topic in topics}
    result = read_studio_guide(
        template=template,
        render_diagnostic_tools=str,
        topic="paper_files_and_supplements",
    )
    assert result["success"] and result["complete"]
    assert result["content"] not in always_sent
    assert "paper_files_and_supplements" in {
        item["topic"]
        for item in read_studio_guide(
            template=template,
            render_diagnostic_tools=str,
            query="files_read",
        )["topics"]
    }
    for phrase in (
        "Choose supplements",
        "main-paper conversion wait lasts up to 1 hour (polling every 30 s)",
        "supplement conversion wait lasts up to 3 hours (polling every 60 s after the main paper becomes ready)",
        "DOCUMENT_SOURCE_MAX_POLLS_PER_WAIT",
        "Source & Files column",
        "View Details -> Files",
        "Upload file in View Details -> Files",
        '"Also save to ABC"',
        '"Retry with ABC"',
        '"Upload locally only"',
        "later background conversion failures are reported on the job in the PDF Jobs panel",
        "Both ABC-imported papers and curator-linked uploaded PDFs can pull supplements from ABC in View Details -> Files",
        "guarded direct submission to ABC where supported",
        '"Delete this paper?"',
        "Reading scope, batches, and benchmarks",
        "header Reading menu",
        "Now reading: (reading_changed)",
        '"Reading scope" shortcuts (All files, Main only, Supplements)',
        "collapsible Audit Log drawer",
        "Run batch is disabled and batch creation is rejected if every paper has no selected files",
        "BATCH_MAX_PARALLEL_PAPERS",
        "MAX_PARALLEL_VALIDATORS",
        "Benchmark snapshots still refuse supplement evidence.",
        "500 rows at a time",
        "p.Tyr318*",
        "w_1118",
        "<UAS:GFP>",
        "verified page_provenance sidecar matching the PDF",
        "hides its false page 1",
        "determined it by bookkeeping",
        "DOCUMENT_MAIN_MAX_CONVERTED_TEXT_BYTES",
        "Documents -> Library -> View Details -> Source",
        "Unlink appears only after a curator-created link exists, removes only the link",
        "get_trace_summary reports reading_scope and selected_file_ids alongside files_read",
        'inspect_saved_studio_resource(action="recent_batches")',
        'inspect_saved_studio_resource(action="batch", batch_id=...)',
        "extraction.files_read events",
        "evidence.unrecorded_records_dropped",
    ):
        assert phrase in result["content"]


def test_v0130_studio_prompts_and_docs_parity():
    import yaml

    template = (ROOT / "packages/alliance/config/agent_studio_system_prompt.md").read_text(encoding="utf-8")
    domain_envelopes = _alliance_guide("domain_envelopes")
    assert "XML, Office/text files, or converted PDFs without verified page provenance" in domain_envelopes
    assert "omit page when the file has no real page numbers (such as converted text)." not in domain_envelopes

    paper_files = _alliance_guide("paper_files_and_supplements")
    assert "batch runs read the main file only" not in paper_files
    assert "Manually uploaded PDFs cannot add files from ABC." not in paper_files
    assert "unless linked to an ABC reference first" not in paper_files
    assert "converted-text files (ABC XML, Word, Excel, or converted text) have no real pages" not in paper_files
    assert "Reading selection (Chat/Flows/Batches), supplement uploads" in template

    domain_workflows = _alliance_guide("domain_workflows")
    for phrase in (
        "Gene expression topic tag:",
        "ATP:0000041",
        "displayed as Positive or Negative in review and Chat Output",
        "disease-model-only",
        "splicing-only",
        "The extraction agent itself never writes to ABC.",
        "ABC_TOPIC_TAG_SUBMISSION_ENABLED",
        "durable receipt pill",
    ):
        assert phrase in domain_workflows
    assert "nothing is written to ABC in v0.13.0" not in domain_workflows

    flow_design = _alliance_guide("flow_design")
    assert "strict_skip auto-accepts" in flow_design
    assert "Accepted earlier: ... | Set aside later: ..." in flow_design
    assert "when nothing on the record stands accepted (revoked or unreviewed)" not in flow_design
    assert "read-only Hidden records dialog opened from the Curation window footer" in flow_design
    assert "collapsed read-only list in the Curation window" not in flow_design

    for topic_id in ("trace_investigation", "trace_and_log_tools"):
        topic_text = _alliance_guide(topic_id)
        assert "`reading_scope`" in topic_text
        assert "`selected_file_ids`" in topic_text
        assert "`files_read`" in topic_text

    limits_guide = _alliance_guide("tool_discovery_and_limits")
    assert "unified server-configured per-paper wall-clock and USD safety limit" in limits_guide
    assert "retired per-specialist deadline" in limits_guide

    prompt_builder_src = (
        ROOT / "backend/src/lib/agent_studio/prompt_builder.py"
    ).read_text(encoding="utf-8")
    assert "fixed columns, export execution mode, or Curation window layout, or fixing a stale layout" in prompt_builder_src

    topic_docs = yaml.safe_load(
        (ROOT / "packages/alliance/agents/gene_expression_topic_tag/docs.yaml").read_text(encoding="utf-8")
    )
    assert "ATP:0000041" in topic_docs["summary"]
    assert "submitted directly to ABC when enabled" in topic_docs["summary"]
    limitations_text = "\n".join(topic_docs["limitations"])
    assert "disease-model-only" in limitations_text
    assert "splicing-only" in limitations_text
    assert "Documents -> Library -> View Details -> Source" in limitations_text
    assert "eligible for direct submission to ABC" in limitations_text
    assert "Nothing is written to ABC by this agent." in limitations_text
    assert "cannot be submitted to ABC until then" not in limitations_text


def test_v0120_studio_readiness_updates_cover_writers_stopped_review_and_document_rules():
    fanout = _alliance_guide("extraction_fanout")
    assert "extraction_fanout.writers_stopped records" in fanout
    assert "stop_ms" in fanout
    assert 'that writer\'s "Done" reply is not the run\'s result.' in fanout

    review = _alliance_guide("review_history")
    assert "(section, page where the file has page numbers, file name, figure or table" in review
    assert "Each validator check receives only quotes tagged to its own claimed fields" in review
    assert "configured_extractor_changed" in review
    assert "the record shows no re-check available" in review
    assert "only a new extraction of the paper can be re-checked" in review
    assert "match_parts" not in review

    validator_inputs = _alliance_guide("validator_inputs")
    assert "selected_inputs.evidence_quotes does not carry file_name" in validator_inputs
    assert "page (when the file has real page numbers), file_name (when present)" in validator_inputs

    domain_envelopes = _alliance_guide("domain_envelopes")
    assert "In a table, each row is one numbered line shown under the table's column names." in domain_envelopes
    assert "invalid_result_cursor" in domain_envelopes
    assert "All selections in one `record_evidence` call must come from one file" in domain_envelopes
    assert "omit page when the file has no real page numbers" in domain_envelopes

    trace_guide = _alliance_guide("trace_investigation")
    assert "`files_read`" in trace_guide
    assert "read studio guide topic `paper_files_and_supplements`" in trace_guide


def test_v0140_studio_readiness_updates_cover_supplements_batch_handoff_models_and_docs():
    template = (ROOT / "packages/alliance/config/agent_studio_system_prompt.md").read_text(encoding="utf-8")
    assert "batch Review & Curate handoff" in template
    paper_files = _alliance_guide("paper_files_and_supplements")
    assert "Manually uploaded PDFs still cannot pull existing supplements from ABC" not in paper_files
    for phrase in (
        "showing file sizes when ABC reports them",
        "tick the converted supplements",
        "Multi-sheet spreadsheets are checked sheet by sheet",
        "omitted-sheets warning naming skipped worksheets and reasons",
        "readable one by one as soon as it finishes converting",
        '"Paused — open AI Curation to continue"',
        "automatically resumes read-only checks without re-requesting conversion",
        "Retry / Add in Library",
        "Both ABC-imported papers and curator-linked uploaded PDFs can pull supplements from ABC",
        "warn which files are not ready yet and have not been read",
        '"Also send to Review & Curate"',
        '"Included in flow"',
        '"Send to Review & Curate"',
        '"Open in Review & Curate"',
        '"Open Review & Curate Queue (N) ->"',
        "?flow_run_id=<batch_id>",
        "warns if ABC supplements are attached",
        "send_to_curation (the separate batch-setup opt-in flag; the setup UI leaves this false when the flow already includes a Curation Handoff step)",
        "successful preparation or reuse clears curation_handoff; always report a recorded curation_handoff failure even when review_session_ids remain",
        "pending, skipped, or failed curation_handoff status/reason/error_code",
    ):
        assert phrase in paper_files

    model_selection = _alliance_guide("model_selection")
    for phrase in (
        "gpt-6.1-terra",
        "medium reasoning by default and high for Experimental Condition Validation",
        "hidden from Agent Studio custom agent selection",
        "gpt-6.2-sol",
        "preserving supported template reasoning",
        "explicit selection of gpt-6.1-terra on a custom agent is rejected",
    ):
        assert phrase in model_selection

    domain_workflows = _alliance_guide("domain_workflows")
    assert "keep uncertain or unexpected ABC write acknowledgments pending without silent replay" in domain_workflows
    assert "ABC has no read-only receipt lookup" in domain_workflows

    flow_design = _alliance_guide("flow_design")
    assert "unprofiled General PDF extraction has no fields in Choose output fields and never offers Review status" in flow_design
    assert "save" in flow_design and "Custom Output Structure in Agent Workshop" in flow_design

    available_agents_doc = (ROOT / "docs/curator/AVAILABLE_AGENTS.md").read_text(encoding="utf-8")
    assert "Nothing is written to ABC directly" not in available_agents_doc
    assert "direct ABC submission is planned for `v0.14.0`" not in available_agents_doc
    assert "header **Submit** button" in available_agents_doc
    assert "Positive" in available_agents_doc and "Negative" in available_agents_doc

    batch_doc = (ROOT / "docs/curator/BATCH_PROCESSING.md").read_text(encoding="utf-8")
    for phrase in (
        "**Also send to Review & Curate**",
        "**Included in flow**",
        "**Send to Review & Curate (N)**",
        "**Open in Review & Curate →**",
        "**Open in Review & Curate** when multiple sessions are ready",
        "**Open Review & Curate Queue (N) →**",
        "**Batch:** filter chip",
        "**three-dot menu (⋮)**",
    ):
        assert phrase in batch_doc

    for rel_path in (
        "docs/curator/AGENT_STUDIO.md",
        "docs/curator/CURATION_FLOWS.md",
        "docs/curator/BEST_PRACTICES.md",
        "docs/curator/README.md",
    ):
        doc_text = (ROOT / rel_path).read_text(encoding="utf-8")
        assert "response's **three-dot menu (⋮)**" not in doc_text
        assert "**Feedback**" in doc_text
        assert "**Agent Studio**" in doc_text
        assert "**Debug ID**" in doc_text

    getting_started_doc = (ROOT / "docs/curator/GETTING_STARTED.md").read_text(encoding="utf-8")
    for phrase in (
        "showing file sizes when ABC reports them",
        "checked sheet by sheet",
        "omitted-sheets warning",
        "**Ready in Curation Review**",
        "**Open in Curation Review**",
        "**Open Curation Queue**",
        "**Prepare for Curation**",
        "previews eligible extraction findings across the current chat session",
    ):
        assert phrase in getting_started_doc

    audit_doc = (ROOT / "docs/developer/agent-studio/CHAT_CAPABILITY_AUDIT.md").read_text(encoding="utf-8")
    assert "resolves via `config/models.yaml` `replaces` to `gpt-6.2-astra`" in audit_doc
    assert "## Release 0.14.0 updates" in audit_doc
    assert "send_to_curation" in audit_doc
    assert "curation_handoff" in audit_doc


def test_v0150_release_guidance_covers_review_pickers_conflicts_evidence_and_abc_relink():
    review_history = _alliance_guide("review_history")
    for phrase in (
        "Show ID badges",
        "excluded from keyboard accept and reject",
        "Clear filters",
        "Clear column filters",
        "Clear all",
        "Accept all validated acts across all non-hidden validated pending records in the session",
        "not table-filtered rows",
        "server-canonicalized save",
        "live typeahead pickers",
        "closing Details does not stop a running round",
        "Manual record creation can succeed even when the follow-up workspace refresh fails",
        "unresolved conflicts block submission and trigger a page-leave warning",
        "Keep my value",
        "Discard my edit",
        "Retry refresh",
        "shared_evidence",
        "replace_existing=false",
    ):
        assert phrase in review_history

    # Neutral core guide stays project-agnostic (no Alliance/MOD-specific leakage).
    core_template = (ROOT / "packages/core/config/agent_studio_system_prompt.md").read_text(encoding="utf-8")
    core_always_sent, _ = prepare_studio_prompt_template(core_template)
    core_review_history = read_studio_guide(
        template=core_template,
        render_diagnostic_tools=str,
        topic="review_history",
    )
    assert core_review_history["success"] and core_review_history["complete"]
    assert core_review_history["content"] not in core_always_sent
    assert "Alliance" not in core_review_history["content"]
    assert "AGMs" not in core_review_history["content"]

    flow_design = _alliance_guide("flow_design")
    for phrase in ("file_id", "file_name", "source_span_ids", "source_fragments"):
        assert phrase in flow_design

    domain_workflows = _alliance_guide("domain_workflows")
    for phrase in (
        "optional per-MOD tag sources configured in ABC_TOPIC_TAG_SOURCE_IDS_JSON",
        "unconfigured MODs use ABC's default source and an invalid configuration blocks submission",
        "click Re-check to load a fresh preview and confirm again",
        "preserve conflict/validation details",
        "Alliance controlled-vocabulary searchable pickers",
        "ontology terms, genes, alleles, AGMs, and references",
    ):
        assert phrase in domain_workflows

    audit_doc = (ROOT / "docs/developer/agent-studio/CHAT_CAPABILITY_AUDIT.md").read_text(encoding="utf-8")
    assert "## Release 0.15.0 updates" in audit_doc
    assert "ALL-1923" in audit_doc
    assert "ALL-1932" in audit_doc
    assert "required on guided file exports" in audit_doc


def test_v0153_studio_readiness_covers_saved_artifact_handoff_single_target_and_warning_recheck():
    import yaml

    expected_flow_design_phrases = (
        "immediately-following standalone non-document validation/lookup step",
        "`selected_inputs`",
        "`FLOW_STEP_SAVED_ARTIFACT_MAX_CANDIDATES`",
        "broken by any intervening step",
        "`batchable=false`",
        "`single_target_step_multiple_candidates`",
        "`saved_artifact_input_coverage` on the step receipt (readable via `get_tool_call_detail`)",
        "surfaced as `Input coverage: ...` in `get_tool_calls_summary`",
    )

    for package in ("core", "alliance"):
        template = (ROOT / f"packages/{package}/config/agent_studio_system_prompt.md").read_text(
            encoding="utf-8"
        )
        result = read_studio_guide(
            template=template, render_diagnostic_tools=str, topic="flow_design"
        )
        assert result["success"] and result["complete"]
        always_sent, _ = prepare_studio_prompt_template(template)
        assert result["content"] not in always_sent
        flow_design = " ".join(result["content"].split())
        for phrase in expected_flow_design_phrases:
            assert phrase in flow_design

    domain_workflows = _alliance_guide("domain_workflows")
    assert (
        "if the paper is relinked, the reviewed tag changes after preview, "
        "a new unconfirmed submission warning appears, or an HTTP 409 conflict occurs"
    ) in domain_workflows

    expected_limitation = (
        "Looks up one gene at a time. In a flow, if the extraction step just before it "
        "saved more than one result, this step receives none of them and says so."
    )
    for agent_dir in ("go_annotations", "orthologs"):
        docs = yaml.safe_load(
            (ROOT / f"packages/alliance/agents/{agent_dir}/docs.yaml").read_text(encoding="utf-8")
        )
        assert expected_limitation in docs["limitations"]

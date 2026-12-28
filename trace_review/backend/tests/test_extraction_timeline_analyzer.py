import json

from src.analyzers.extraction_timeline import (
    SUMMARY_TEXT_LIMIT,
    ExtractionTimelineAnalyzer,
    feedback_trace_sibling_ids,
)


def _write_event(directory, trace_id, event):
    path = directory / f"{trace_id}.jsonl"
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(event))
        handle.write("\n")


def _event(trace_id, sequence, event_type, **overrides):
    base = {
        "schema_version": "extraction_trace_event.v1",
        "event_type": event_type,
        "event_id": f"evt-{trace_id}-{sequence}",
        "sequence": sequence,
        "trace_id": trace_id,
        "observation_id": "obs-root",
        "domain_pack_id": "agr.alliance.gene_expression",
        "tool_call_id": None,
        "input_summary": {},
        "output_summary": {},
        "validation": {},
        "metadata": {},
        "timestamp": f"2026-05-29T00:00:0{sequence}Z",
    }
    base.update(overrides)
    return base


def test_analyzer_merges_durable_events_and_agents_sdk_tool_observations(tmp_path, monkeypatch):
    monkeypatch.setenv("EXTRACTION_TRACE_EVENT_DIR", str(tmp_path))
    _write_event(
        tmp_path,
        "trace-main",
        _event(
            "trace-main",
            1,
            "model.reasoning_summary.request",
            input_summary={
                "preview": {
                    "availability": "present",
                    "reasoning_effort": "medium",
                    "requested_summary": "auto",
                }
            },
        ),
    )
    _write_event(
        tmp_path,
        "trace-main",
        _event(
            "trace-main",
            2,
            "model.reasoning_summary.output",
            output_summary={"preview": {"summary_text": "Checked resolver evidence."}},
        ),
    )
    _write_event(
        tmp_path,
        "trace-main",
        _event(
            "trace-main",
            3,
            "validation.failure",
            validation={"status": "needs_patch", "errors": [{"message": "missing evidence"}]},
            metadata={"tool_name": "validate_gene_expression_candidate"},
        ),
    )

    observations = [
        {
            "id": "gen-1",
            "type": "GENERATION",
            "startTime": "2026-05-29T00:00:04Z",
            "model": "gpt-5.4-mini",
            "input": [
                {
                    "type": "function_call",
                    "call_id": "call-resolve",
                    "name": "resolve_domain_field_term",
                    "arguments": json.dumps({"candidate_id": "gex-candidate-1"}),
                    "status": "completed",
                },
                {
                    "type": "function_call_output",
                    "call_id": "call-resolve",
                    "output": json.dumps({"status": "ok"}),
                },
            ],
            "output": {},
        }
    ]

    timeline = ExtractionTimelineAnalyzer.analyze(
        trace_id="trace-main",
        raw_trace={"name": "gene expression trace"},
        observations=observations,
    )

    assert timeline["schema_version"] == "extraction_timeline_analyzer.v10"
    assert timeline["durable_event_count"] == 3
    assert timeline["observation_event_count"] == 1
    assert timeline["reasoning_summary"]["status"] == "present"
    assert timeline["reasoning_summary"]["summaries"] == ["Checked resolver evidence."]
    assert timeline["event_type_counts"]["openai_agents.function_call"] == 1
    assert timeline["size_summary"]["largest_events"]
    assert [item["event_type"] for item in timeline["timeline"]] == [
        "model.reasoning_summary.request",
        "model.reasoning_summary.output",
        "validation.failure",
        "openai_agents.function_call",
    ]


def test_analyzer_filters_and_expands_sibling_durable_events(tmp_path, monkeypatch):
    monkeypatch.setenv("EXTRACTION_TRACE_EVENT_DIR", str(tmp_path))
    _write_event(
        tmp_path,
        "trace-main",
        _event(
            "trace-main",
            1,
            "specialist_tool_call.completed",
            metadata={"tool_name": "resolve_domain_field_term"},
            input_summary={"preview": {"candidate_id": "gex-candidate-1"}},
            output_summary={"preview": {"message": "main resolver complete"}},
        ),
    )
    _write_event(
        tmp_path,
        "trace-sibling",
        _event(
            "trace-sibling",
            1,
            "specialist_tool_call.completed",
            metadata={"tool_name": "validate_gene_expression_candidate"},
            input_summary={"preview": {"candidate_id": "gex-candidate-2"}},
            output_summary={"preview": {"message": "sibling validator complete"}},
        ),
    )

    timeline = ExtractionTimelineAnalyzer.analyze(
        trace_id="trace-main",
        raw_trace={},
        observations=[],
        tool_name="validate_gene_expression_candidate",
        sibling_trace_ids=["trace-sibling"],
    )

    assert timeline["event_count"] == 1
    assert timeline["sibling_trace_ids"] == ["trace-sibling"]
    assert timeline["timeline"][0]["event_trace_id"] == "trace-sibling"
    assert timeline["timeline"][0]["tool_name"] == "validate_gene_expression_candidate"


def test_analyzer_expands_sibling_observation_events_without_local_durable_files(tmp_path, monkeypatch):
    monkeypatch.setenv("EXTRACTION_TRACE_EVENT_DIR", str(tmp_path))
    sibling_observations = {
        "trace-sibling": [
            {
                "id": "obs-mirrored-event",
                "name": "extraction_trace_event",
                "input": _event(
                    "trace-sibling",
                    1,
                    "specialist_tool_call.completed",
                    metadata={"tool_name": "record_evidence"},
                    output_summary={"preview": {"message": "mirrored sibling durable event"}},
                ),
            },
            {
                "id": "gen-sibling",
                "type": "GENERATION",
                "startTime": "2026-05-29T00:00:02Z",
                "model": "gpt-5.4-mini",
                "input": [
                    {
                        "type": "function_call",
                        "call_id": "call-sibling-resolve",
                        "name": "resolve_domain_field_term",
                        "arguments": json.dumps({"candidate_id": "gex-candidate-2"}),
                        "status": "completed",
                    },
                    {
                        "type": "function_call_output",
                        "call_id": "call-sibling-resolve",
                        "output": json.dumps({"status": "ok"}),
                    },
                ],
                "output": {},
            },
        ]
    }

    timeline = ExtractionTimelineAnalyzer.analyze(
        trace_id="trace-main",
        raw_trace={},
        observations=[],
        sibling_trace_ids=["trace-sibling"],
        sibling_observations_by_trace_id=sibling_observations,
    )

    assert timeline["local_durable_event_count"] == 0
    assert timeline["langfuse_durable_event_count"] == 1
    assert timeline["observation_event_count"] == 1
    assert timeline["event_type_counts"]["specialist_tool_call.completed"] == 1
    assert timeline["event_type_counts"]["openai_agents.function_call"] == 1
    assert [item["event_trace_id"] for item in timeline["timeline"]] == [
        "trace-sibling",
        "trace-sibling",
    ]
    assert [item["tool_name"] for item in timeline["timeline"]] == [
        "record_evidence",
        "resolve_domain_field_term",
    ]


def test_analyzer_renders_concise_structured_output_summaries(tmp_path, monkeypatch):
    monkeypatch.setenv("EXTRACTION_TRACE_EVENT_DIR", str(tmp_path))
    _write_event(
        tmp_path,
        "trace-main",
        _event(
            "trace-main",
            1,
            "specialist_tool_call.completed",
            metadata={"tool_name": "resolve_domain_field_term"},
            output_summary={
                "preview": {
                    "status": "ok",
                    "summary": "Resolved FBbt term.",
                    "term_id": "FBbt:00000001",
                }
            },
        ),
    )
    _write_event(
        tmp_path,
        "trace-main",
        _event(
            "trace-main",
            2,
            "specialist_tool_call.completed",
            metadata={"tool_name": "record_evidence"},
            output_summary={
                "preview": {
                    "evidence_record_id": "evidence-record-1",
                    "candidate_id": "gex-candidate-1",
                }
            },
        ),
    )

    timeline = ExtractionTimelineAnalyzer.analyze(
        trace_id="trace-main",
        raw_trace={},
        observations=[],
        include_raw_outputs=False,
    )

    assert timeline["timeline"][0]["output"] == "status: ok; summary: Resolved FBbt term."
    assert timeline["timeline"][1]["output"] == (
        '{"candidate_id":"gex-candidate-1","evidence_record_id":"evidence-record-1"}'
    )

    raw_timeline = ExtractionTimelineAnalyzer.analyze(
        trace_id="trace-main",
        raw_trace={},
        observations=[],
        include_raw_outputs=True,
    )
    assert raw_timeline["timeline"][0]["output"]["preview"]["term_id"] == "FBbt:00000001"


def test_analyzer_reports_payload_sizes_from_new_and_legacy_trace_events(
    tmp_path,
    monkeypatch,
):
    monkeypatch.setenv("EXTRACTION_TRACE_EVENT_DIR", str(tmp_path))
    _write_event(
        tmp_path,
        "trace-main",
        _event(
            "trace-main",
            1,
            "specialist_tool_call.completed",
            metadata={"tool_name": "ask_gene_expression_specialist"},
            output_summary={
                "preview": {
                    "preview": "x" * 100,
                    "truncated": True,
                    "length": 6_700_000,
                },
                "bounded": True,
            },
        ),
    )
    _write_event(
        tmp_path,
        "trace-main",
        _event(
            "trace-main",
            2,
            "tool_call.completed",
            metadata={"tool_name": "compact_tool"},
            output_summary={
                "preview": {"status": "ok"},
                "size": {
                    "kind": "object",
                    "json_chars": 42,
                    "json_bytes": 42,
                    "estimated_tokens": 11,
                },
                "bounded": True,
            },
        ),
    )

    timeline = ExtractionTimelineAnalyzer.analyze(
        trace_id="trace-main",
        raw_trace={},
        observations=[],
    )

    size_summary = timeline["size_summary"]
    assert size_summary["output_json_chars"] >= 6_700_042
    assert size_summary["estimated_exchange_tokens"] >= 1_675_000
    assert size_summary["threshold_counts"]["1000000"] == 1
    largest = size_summary["largest_events"][0]
    assert largest["direction"] == "output"
    assert largest["json_chars"] == 6_700_000
    assert largest["event_type"] == "specialist_tool_call.completed"
    assert timeline["timeline"][0]["output_size"]["source"] == (
        "truncated_preview_length"
    )


def test_analyzer_reads_langfuse_mirrored_extraction_trace_events(monkeypatch, tmp_path):
    monkeypatch.setenv("EXTRACTION_TRACE_EVENT_DIR", str(tmp_path))
    observations = [
        {
            "id": "obs-event",
            "name": "extraction_trace_event",
            "input": _event(
                "trace-main",
                1,
                "specialist_tool_call.started",
                tool_call_id="call-specialist-1",
                metadata={"tool_name": "search_document"},
            ),
        }
    ]

    timeline = ExtractionTimelineAnalyzer.analyze(
        trace_id="trace-main",
        raw_trace={},
        observations=observations,
    )

    assert timeline["durable_event_count"] == 1
    assert timeline["local_durable_event_count"] == 0
    assert timeline["langfuse_durable_event_count"] == 1
    assert timeline["timeline"][0]["tool_call_id"] == "call-specialist-1"


def test_analyzer_synthesizes_feedback_trace_artifact_events(monkeypatch, tmp_path):
    monkeypatch.setenv("EXTRACTION_TRACE_EVENT_DIR", str(tmp_path))
    feedback_trace_data = {
        "captured_at": "2026-05-29T00:00:00Z",
        "traces": [
            {
                "trace_id": "trace-main",
                "timestamp": "2026-05-29T00:00:01Z",
                "tool_calls": [
                    {
                        "name": "resolve_domain_field_term",
                        "duration_ms": 17,
                        "status": "ok",
                    }
                ],
            }
        ],
    }

    timeline = ExtractionTimelineAnalyzer.analyze(
        trace_id="trace-main",
        raw_trace={},
        observations=[],
        feedback_trace_data=feedback_trace_data,
    )

    assert timeline["feedback_artifact_event_count"] == 1
    assert timeline["timeline"][0]["event_type"] == "stored_feedback.tool_call"
    assert timeline["timeline"][0]["tool_name"] == "resolve_domain_field_term"


def test_analyzer_expands_stored_feedback_sibling_trace_artifacts(monkeypatch, tmp_path):
    monkeypatch.setenv("EXTRACTION_TRACE_EVENT_DIR", str(tmp_path))
    feedback_trace_data = {
        "captured_at": "2026-05-29T00:00:00Z",
        "traces": [
            {
                "trace_id": "trace-main",
                "timestamp": "2026-05-29T00:00:01Z",
                "tool_calls": [{"name": "resolve_domain_field_term", "status": "ok"}],
            },
            {
                "trace_id": "trace-sibling",
                "timestamp": "2026-05-29T00:00:02Z",
                "tool_calls": [{"name": "validate_gene_expression_candidate", "status": "failed"}],
            },
        ],
    }

    sibling_ids = feedback_trace_sibling_ids("trace-main", feedback_trace_data)
    timeline = ExtractionTimelineAnalyzer.analyze(
        trace_id="trace-main",
        raw_trace={},
        observations=[],
        sibling_trace_ids=sibling_ids,
        feedback_trace_data=feedback_trace_data,
    )

    assert sibling_ids == ["trace-sibling"]
    assert timeline["feedback_artifact_event_count"] == 2
    assert timeline["sibling_trace_ids"] == ["trace-sibling"]
    assert [item["event_trace_id"] for item in timeline["timeline"]] == ["trace-main", "trace-sibling"]


def test_evidence_revisions_summarizes_history_and_scope_refusals():
    timeline = {
        "schema_version": "extraction_timeline_analyzer.v1",
        "trace_id": "trace-main",
        "query": {"tool_name": "record_evidence"},
        "timeline": [
            {
                "index": 1,
                "timestamp": "2026-06-08T00:00:01Z",
                "source": "durable_event",
                "event_trace_id": "trace-main",
                "event_type": "evidence.summary",
                "event_id": "evt-evidence",
                "tool_name": "record_evidence",
                "agent": "validator:anatomy",
                "output": {
                    "preview": {
                        "evidence_records": [
                            {
                                "evidence_record_id": "ev-1",
                                "entity": "pat-3 neuron",
                                "verified_quote": "Updated exact neuron expression quote.",
                                "page": 5,
                                "section": "Results",
                                "chunk_id": "chunk-new",
                                "source_span_ids": ["chunk-new:s0001:c0000-c0040:bbbbbbbb"],
                                "pending_ref_id": "gene-expression-annotation-pat-3-neuron",
                                "field_path": "expression_pattern.where_expressed.anatomical_structure",
                                "field_paths": [
                                    "expression_pattern.where_expressed.anatomical_structure"
                                ],
                                "envelope_targets": [
                                    {
                                        "pending_ref_id": "gene-expression-annotation-pat-3-neuron",
                                        "field_path": (
                                            "expression_pattern.where_expressed."
                                            "anatomical_structure"
                                        ),
                                    }
                                ],
                                "evidence_revision_history": [
                                    {
                                        "revision": 1,
                                        "replaced_at": "2026-06-08T00:00:00Z",
                                        "previous_source": {
                                            "verified_quote": "Old broad quote.",
                                            "page": 4,
                                            "section": "Results",
                                            "chunk_id": "chunk-old",
                                            "source_span_ids": [
                                                "chunk-old:s0001:c0000-c0020:aaaaaaaa"
                                            ],
                                        },
                                    }
                                ],
                            }
                        ]
                    },
                    "bounded": True,
                },
                "validation": {},
            },
            {
                "index": 2,
                "timestamp": "2026-06-08T00:00:02Z",
                "event_trace_id": "trace-main",
                "event_type": "tool_call.completed",
                "event_id": "evt-forbidden",
                "tool_name": "record_evidence",
                "agent": "validator:anatomy",
                "output": {
                    "preview": {
                        "status": "forbidden",
                        "message": (
                            "Validators may only update evidence records supplied "
                            "for this validation target."
                        ),
                        "evidence_record_id": "ev-outside",
                        "allowed_evidence_record_ids": ["ev-1"],
                        "target_field_path": (
                            "expression_pattern.where_expressed."
                            "anatomical_structure"
                        ),
                    }
                },
                "validation": {},
            },
        ],
    }

    revisions = ExtractionTimelineAnalyzer.evidence_revisions(timeline)

    assert revisions["schema_version"] == "evidence_revisions.v1"
    assert revisions["summary"]["evidence_record_count"] == 1
    assert revisions["summary"]["updated_evidence_record_count"] == 1
    assert revisions["summary"]["revision_count"] == 1
    assert revisions["summary"]["scope_refusal_count"] == 1
    assert revisions["query"] == {"tool_name": "record_evidence"}

    record = revisions["evidence_records"][0]
    assert record["evidence_record_id"] == "ev-1"
    assert record["current_source"]["verified_quote_preview"] == "Updated exact neuron expression quote."
    assert record["current_source"]["page"] == "5"
    assert record["target"]["field_paths"] == [
        "expression_pattern.where_expressed.anatomical_structure"
    ]
    assert record["target"]["envelope_targets"] == [
        {
            "pending_ref_id": "gene-expression-annotation-pat-3-neuron",
            "field_path": "expression_pattern.where_expressed.anatomical_structure",
        }
    ]

    revision = record["revisions"][0]
    assert revision["before_quote_preview"] == "Old broad quote."
    assert revision["after_quote_preview"] == "Updated exact neuron expression quote."
    assert revision["previous_source"]["chunk_id"] == "chunk-old"
    assert revision["current_source"]["chunk_id"] == "chunk-new"
    assert revision["changed_by"] == {
        "agent": "validator:anatomy",
        "tool_name": "record_evidence",
        "event_type": "evidence.summary",
        "event_trace_id": "trace-main",
    }

    refusal = revisions["scope_refusals"][0]
    assert refusal["evidence_record_id"] == "ev-outside"
    assert refusal["allowed_evidence_record_ids"] == ["ev-1"]
    assert refusal["target_field_path"] == (
        "expression_pattern.where_expressed.anatomical_structure"
    )
    assert "supplied target scope" in refusal["diagnostic"]
    assert "evidence_revision_history" not in json.dumps(revisions)


def test_context_compaction_measurements_survive_timeline_extraction(tmp_path, monkeypatch):
    monkeypatch.setenv("EXTRACTION_TRACE_EVENT_DIR", str(tmp_path))
    metrics = {"policy": "native_compaction", "native_compactions": 2,
               "compacted_prefix_items": 40,
               "archive_healthy": True, "input_item_count": 12}
    _write_event(tmp_path, "trace-context", _event("trace-context", 1, "runtime.context_view",
                 output_summary={"preview": metrics}, metadata={"agent": "extractor"}))
    timeline = ExtractionTimelineAnalyzer.analyze(trace_id="trace-context", raw_trace={}, observations=[], include_raw_outputs=True)
    assert timeline["event_type_counts"] == {"runtime.context_view": 1}
    assert timeline["timeline"][0]["output"]["preview"] == metrics


def test_capacity_event_writer_and_timeline_keep_counts_and_redact_credentials(tmp_path, monkeypatch):
    import importlib.util
    import sys
    from pathlib import Path
    # Load the actual application writer without colliding with TraceReview's src package.
    path = next((parent / "backend/src/lib/openai_agents/extraction_trace_events.py"
        for parent in Path(__file__).resolve().parents
        if (parent / "backend/src/lib/openai_agents/extraction_trace_events.py").exists()), Path("/missing"))
    if not path.exists():
        path = Path("/app/backend/src/lib/openai_agents/extraction_trace_events.py")
    spec = importlib.util.spec_from_file_location("capacity_event_writer_fixture", path)
    writer = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = writer
    spec.loader.exec_module(writer)
    monkeypatch.setenv("EXTRACTION_TRACE_EVENT_DIR", str(tmp_path))
    monkeypatch.setattr(writer, "_mirror_to_langfuse", lambda event: None)
    metrics = {"input_tokens_before": 950000, "input_tokens_after": 250000,
        "token_count_requests": 9, "token_count_duration_ms": 42.5,
        "standalone_compactions": 1, "capacity_ingress_payloads": 2, "pending_payloads": 1}
    writer.start_extraction_trace_run(trace_id="capacity")
    try:
        writer.write_extraction_trace_event(event_type="runtime.context_capacity",
            output_summary={**metrics, "access_token": "private"})
    finally:
        writer.clear_extraction_trace_run()
    result = ExtractionTimelineAnalyzer.analyze(trace_id="capacity", raw_trace={}, observations=[], include_raw_outputs=True)
    assert result["timeline"][0]["output"]["preview"] == {**metrics, "access_token": "<redacted>"}


def test_validation_review_operations_keep_exact_history_refs(tmp_path, monkeypatch):
    monkeypatch.setenv('EXTRACTION_TRACE_EVENT_DIR', str(tmp_path))
    _write_event(tmp_path, 'review', _event('review', 1, 'validation_review.review_response',
        output_summary={'preview': {'artifact_id': 'artifact', 'fact_id': 'decision-fact',
                                    'sha256': 'exact-body', 'content': {'reason': 'Caveat accepted'}}}))
    result = ExtractionTimelineAnalyzer.analyze(trace_id='review', raw_trace={}, observations=[], include_raw_outputs=True)
    assert result['validation_review']['event_count'] == 1
    assert result['validation_review']['events'][0]['output']['preview']['fact_id'] == 'decision-fact'


def test_chat_review_plan_coverage_and_phase_are_visible(tmp_path, monkeypatch):
    monkeypatch.setenv('EXTRACTION_TRACE_EVENT_DIR', str(tmp_path))
    kinds = ['review_chat_plan', 'review_coverage', 'review_validator_config', 'chat_phase']
    for sequence, kind in enumerate(kinds, 1):
        _write_event(tmp_path, 'chat-review', _event('chat-review', sequence, 'validation_review.' + kind,
            output_summary={'preview': {'artifact_id': 'artifact', 'episode_id': 'episode',
                                        'actor_id': 'supervisor', 'plan_ref': 'plan'}}))
    result = ExtractionTimelineAnalyzer.analyze(trace_id='chat-review', raw_trace={}, observations=[], include_raw_outputs=True)
    assert result['validation_review']['event_count'] == 4
    assert [item['event_type'] for item in result['validation_review']['events']] == ['validation_review.' + kind for kind in kinds]


def test_workspace_curator_rounds_are_visible_with_exact_request_history(tmp_path, monkeypatch):
    monkeypatch.setenv('EXTRACTION_TRACE_EVENT_DIR', str(tmp_path))
    for sequence, kind in enumerate(['workspace_operation', 'workspace_revalidation_request', 'review_episode_abandoned'], 1):
        _write_event(tmp_path, 'workspace-round', _event('workspace-round', sequence, 'validation_review.' + kind,
            output_summary={'preview': {'operation_id': 'round', 'fact_id': 'request', 'sha256': 'exact-request'}}))
    result = ExtractionTimelineAnalyzer.analyze(trace_id='workspace-round', raw_trace={}, observations=[], include_raw_outputs=True)
    assert result['validation_review']['event_count'] == 3
    assert len(result['workspace_validation_review']['events']) == 3
    assert result['workspace_validation_review']['events'][1]['output']['preview']['sha256'] == 'exact-request'


def test_runtime_unavailable_work_retains_operational_reason_and_exact_fact(tmp_path, monkeypatch):
    monkeypatch.setenv("EXTRACTION_TRACE_EVENT_DIR", str(tmp_path))
    content = {"work_id": "affected-work", "outcome": {
        "state": "not_admitted", "reason": "configured_validator_unavailable", "resource": None}}
    _write_event(tmp_path, "unavailable", _event("unavailable", 1, "validation_review.review_outcome",
        output_summary={"preview": {"artifact_id": "artifact", "fact_id": "failure-fact", "sha256": "exact-sha",
            "kind": "review_outcome", "content": content}}))
    result = ExtractionTimelineAnalyzer.analyze(trace_id="unavailable", raw_trace={}, observations=[], include_raw_outputs=True)
    event = result["validation_review"]["events"][0]["output"]["preview"]
    assert event["fact_id"] == "failure-fact"
    assert event["sha256"] == "exact-sha"
    assert event["content"] == content


def test_optional_absence_source_and_assessment_retain_exact_history(tmp_path, monkeypatch):
    monkeypatch.setenv("EXTRACTION_TRACE_EVENT_DIR", str(tmp_path))
    bodies = {
        "validation_source_input": {"input": {"binding_id": "optional.lookup", "absent_inputs": ["query"],
            "selected_inputs": {}, "input_selectors": {"query": {"source": "payload", "path": "term", "required": False}},
            "evidence": []}, "request": None},
        "review_response": {"entries": [{"target_id": "target", "applicability_ref": {
            "fact_id": "absence-fact", "sha256": "exact-source"}, "absence_assessment": "unresolved",
            "action": "accept", "reason": "Source remains ambiguous"}]},
    }
    for sequence, (kind, content) in enumerate(bodies.items(), 1):
        _write_event(tmp_path, "absence", _event("absence", sequence, "validation_review." + kind,
            output_summary={"preview": {"fact_id": kind, "sha256": "exact-" + kind, "content": content}}))
    result = ExtractionTimelineAnalyzer.analyze(trace_id="absence", raw_trace={}, observations=[], include_raw_outputs=True)
    assert result["validation_review"]["event_count"] == 2
    for event, (kind, content) in zip(result["validation_review"]["events"], bodies.items(), strict=True):
        assert event["output"]["preview"]["content"] == content
        assert event["output"]["preview"]["sha256"] == "exact-" + kind


def test_fanout_plan_writers_and_finalize_are_visible(tmp_path, monkeypatch):
    monkeypatch.setenv('EXTRACTION_TRACE_EVENT_DIR', str(tmp_path))
    kinds = [
        ('plan_submitted', {'path': 'writers', 'planned_records': 7, 'writer_count': 3}),
        ('writer_failed', {'writer': 1, 'attempt': 1, 'provider_error_code': 'unsupported_parameter', 'rerun': True}),
        ('writer_rerun_started', {'writer': 1, 'attempt': 2, 'removed_candidate_ids': ['obj-1']}),
        ('writer_rerun_finished', {'writer': 1, 'attempt': 2, 'outcome': 'succeeded'}),
        ('writer_completed', {'writer': 2, 'assigned_count': 2, 'staged_count': 1}),
        ('finalize_attempt', {'attempt': 1, 'finalized': True}),
    ]
    for sequence, (kind, summary) in enumerate(kinds, 1):
        _write_event(tmp_path, 'fanout', _event('fanout', sequence, 'extraction_fanout.' + kind,
                                                output_summary=summary))
    _write_event(tmp_path, 'fanout', _event('fanout', 7, 'extraction_builder.candidate_mutation'))

    result = ExtractionTimelineAnalyzer.analyze(trace_id='fanout', raw_trace={}, observations=[], include_raw_outputs=True)

    events = result['extraction_fanout']['events']
    assert [item['event_type'] for item in events] == ['extraction_fanout.' + kind for kind, _ in kinds]
    assert events[4]['output'] == {'writer': 2, 'assigned_count': 2, 'staged_count': 1}
    assert events[2]['output']['removed_candidate_ids'] == ['obj-1']


def test_document_search_rerank_preserves_outcomes_and_usage_in_timeline_and_diagnostics(tmp_path, monkeypatch):
    monkeypatch.setenv("EXTRACTION_TRACE_EVENT_DIR", str(tmp_path))
    success = {
        "provider": "gemini_decisions", "model": "gemini-decision-2", "rubric_version": "document-retrieval-v1",
        "outcome": "completed", "candidate_count": 3, "scored_count": 3, "kept_count": 2, "filtered_out_count": 1,
        "apply_relevance_filter": True, "min_relevance": 0.5, "top_rerank_score": 0.9,
        "input_tokens": 712, "cached_input_tokens": 0, "output_tokens": 12, "duration_ms": 114.2,
    }
    fully_filtered = {
        **success, "kept_count": 0, "filtered_out_count": 3, "top_rerank_score": 0.2, "cached_input_tokens": 128,
    }
    failure = {
        **success, "outcome": "provider_failure", "scored_count": 0, "kept_count": 0, "filtered_out_count": 0,
        "apply_relevance_filter": False, "min_relevance": None, "top_rerank_score": None,
        "input_tokens": None, "cached_input_tokens": None, "output_tokens": None,
    }
    expected = [success, fully_filtered, failure]
    for sequence, summary in enumerate(expected, 1):
        metadata = {**summary, "request_id": "private-id", "extra": {"query": "private-query"}}
        _write_event(tmp_path, "search", _event("search", sequence, "document_search.rerank", metadata=metadata))
    _write_event(tmp_path, "search", _event("search", 4, "tool_call.completed", metadata={"agent": "reader"}))

    result = ExtractionTimelineAnalyzer.analyze(trace_id="search", raw_trace={}, observations=[])
    report = ExtractionTimelineAnalyzer.diagnostic_report(result)
    assert result["event_type_counts"]["document_search.rerank"] == 3
    assert [item["rerank"] for item in result["timeline"][:3]] == expected
    assert result["timeline"][3]["agent"] == "reader"
    assert "rerank" not in result["timeline"][3]
    for view in (result, report):
        assert view["document_search_rerank"]["events"] == result["timeline"][:3]
        assert "private-" not in json.dumps(view)

    filtered = ExtractionTimelineAnalyzer.analyze(
        trace_id="search", raw_trace={}, observations=[], event_type="tool_call.completed",
    )
    assert "document_search_rerank" not in filtered
    assert "document_search_rerank" not in ExtractionTimelineAnalyzer.diagnostic_report(filtered)


def test_document_search_rerank_bounds_text_and_excludes_nested_metadata_even_in_raw_mode(tmp_path, monkeypatch):
    monkeypatch.setenv("EXTRACTION_TRACE_EVENT_DIR", str(tmp_path))
    metadata = {
        "model": "x" * (SUMMARY_TEXT_LIMIT + 1), "provider": {"private": "content"},
        "input_tokens": ["private"], "tool_name": "private-tool", "agent": "private-agent",
    }
    _write_event(tmp_path, "search", _event("search", 1, "document_search.rerank", metadata=metadata))

    result = ExtractionTimelineAnalyzer.analyze(
        trace_id="search", raw_trace={}, observations=[], include_raw_args=True, include_raw_outputs=True,
    )
    assert result["timeline"][0]["rerank"] == {"model": "x" * (SUMMARY_TEXT_LIMIT - 3) + "..."}
    assert "private" not in json.dumps(result)


def test_review_quick_check_shadow_answers_are_visible_in_timeline_and_diagnostics(tmp_path, monkeypatch):
    monkeypatch.setenv('EXTRACTION_TRACE_EVENT_DIR', str(tmp_path))
    summary = {
        'packet_id': 'packet-1', 'wording_id': 'v6-shadow', 'model': 'gpt-6-luna', 'mode': 'shadow',
        'status': 'completed', 'latency_ms': 412, 'usage': {'input': 6916, 'cached_input': 0},
        'calls': [{'order': 'forward', 'latency_ms': 401}, {'order': 'reversed', 'latency_ms': 412}],
        'routes': {'balanced': {'skip': 1, 'remove': 1, 'sol': 1}},
        'records': [
            {'record': 'R1', 'kind': 'object', 'routes': {'balanced': 'skip'}, 'average': {'scope_lenient': 1.0}},
            {'record': 'R2', 'kind': 'object', 'routes': {'balanced': 'remove'}, 'average': {'scope_lenient': 0.01}},
            {'record': 'R3', 'kind': 'sub_record', 'routes': {'balanced': 'sol'},
             'route_reasons': {'balanced': 'sub_record'}},
        ],
    }
    # The shape write_extraction_trace_event stores: the payload under preview, plus its size.
    stored = {'preview': summary, 'preview_length': len(json.dumps(summary, sort_keys=True)),
              'size': {'kind': 'mapping', 'json_chars': 640, 'json_bytes': 640, 'estimated_tokens': 160,
                       'top_level_keys': len(summary)},
              'bounded': True}
    _write_event(tmp_path, 'shadow', _event('shadow', 1, 'review_quick_check.shadow', output_summary=stored))
    _write_event(tmp_path, 'shadow', _event('shadow', 2, 'extraction_builder.candidate_mutation'))

    result = ExtractionTimelineAnalyzer.analyze(trace_id='shadow', raw_trace={}, observations=[], include_raw_outputs=True)

    events = result['review_quick_check']['events']
    assert [item['event_type'] for item in events] == ['review_quick_check.shadow']
    assert events[0]['output'] == stored
    assert 'calibration only' in result['review_quick_check']['note']
    report = ExtractionTimelineAnalyzer.diagnostic_report(result)
    assert report['review_quick_check']['events'][0]['output']['preview']['routes'] == {
        'balanced': {'skip': 1, 'remove': 1, 'sol': 1}}
    brief = ExtractionTimelineAnalyzer.analyze(trace_id='shadow', raw_trace={}, observations=[])
    assert brief['review_quick_check']['events'][0]['output'] == 'status: completed'


def test_review_quick_check_strict_skip_events_use_active_gating_note(tmp_path, monkeypatch):
    monkeypatch.setenv('EXTRACTION_TRACE_EVENT_DIR', str(tmp_path))
    summary = {
        'packet_id': 'packet-1', 'wording_id': 'v6-shadow', 'model': 'gpt-6-luna', 'mode': 'strict_skip',
        'status': 'completed', 'latency_ms': 280, 'auto_accepted_record_count': 2,
        'auto_accepted_handle_count': 2, 'skipped_reviewer': True, 'decision_id': 'dec-1',
        'routes': {'strict': {'skip': 2, 'remove': 0, 'sol': 0}},
        'records': [
            {'record': 'R1', 'kind': 'object', 'routes': {'strict': 'skip'}, 'applied_route': 'skip'},
            {'record': 'R2', 'kind': 'object', 'routes': {'strict': 'skip'}, 'applied_route': 'skip'},
        ],
    }
    stored = {'preview': summary, 'preview_length': len(json.dumps(summary, sort_keys=True)),
              'size': {'kind': 'mapping', 'json_chars': 512, 'json_bytes': 512, 'estimated_tokens': 128,
                       'top_level_keys': len(summary)},
              'bounded': True}
    _write_event(tmp_path, 'active', _event('active', 1, 'review_quick_check.strict_skip', output_summary=stored))

    result = ExtractionTimelineAnalyzer.analyze(trace_id='active', raw_trace={}, observations=[], include_raw_outputs=True)

    events = result['review_quick_check']['events']
    assert [item['event_type'] for item in events] == ['review_quick_check.strict_skip']
    note = result['review_quick_check']['note']
    assert 'Active strict_skip' in note and 'auto-accepted' in note
    assert 'validation_review.quick_check:<model>' in note
    assert 'calibration only' not in note
    report = ExtractionTimelineAnalyzer.diagnostic_report(result)
    assert report['review_quick_check']['events'][0]['output']['preview']['skipped_reviewer'] is True
    brief = ExtractionTimelineAnalyzer.analyze(trace_id='active', raw_trace={}, observations=[])
    assert brief['review_quick_check']['events'][0]['output'] == 'status: completed'


def test_review_quick_check_strict_skip_preserves_gemini_provider_metadata(tmp_path, monkeypatch):
    monkeypatch.setenv('EXTRACTION_TRACE_EVENT_DIR', str(tmp_path))
    summary = {
        'packet_id': 'packet-2', 'wording_id': 'v6-shadow', 'provider': 'gemini',
        'model': 'gemini-decision-2', 'mode': 'strict_skip',
        'status': 'completed', 'latency_ms': 210, 'auto_accepted_record_count': 1,
        'auto_accepted_handle_count': 1, 'skipped_reviewer': True, 'decision_id': 'dec-2',
        'routes': {'strict': {'skip': 1, 'remove': 0, 'sol': 0}},
        'records': [{'record': 'R1', 'kind': 'object', 'routes': {'strict': 'skip'}, 'applied_route': 'skip'}],
    }
    stored = {'preview': summary, 'preview_length': len(json.dumps(summary, sort_keys=True)),
              'size': {'kind': 'mapping', 'json_chars': 512, 'json_bytes': 512, 'estimated_tokens': 128,
                       'top_level_keys': len(summary)},
              'bounded': True}
    _write_event(tmp_path, 'active-gemini', _event('active-gemini', 1, 'review_quick_check.strict_skip', output_summary=stored))

    result = ExtractionTimelineAnalyzer.analyze(trace_id='active-gemini', raw_trace={}, observations=[], include_raw_outputs=True)

    assert result['review_quick_check']['events'][0]['output']['preview']['provider'] == 'gemini'
    assert result['review_quick_check']['events'][0]['output']['preview']['model'] == 'gemini-decision-2'
    assert 'validation_review.quick_check:<model>' in result['review_quick_check']['note']


def test_review_quick_check_section_is_absent_when_no_check_ran(tmp_path, monkeypatch):
    monkeypatch.setenv('EXTRACTION_TRACE_EVENT_DIR', str(tmp_path))
    _write_event(tmp_path, 'plain', _event('plain', 1, 'extraction_builder.candidate_mutation'))

    result = ExtractionTimelineAnalyzer.analyze(trace_id='plain', raw_trace={}, observations=[], include_raw_outputs=True)

    assert 'review_quick_check' not in result
    assert 'review_quick_check' not in ExtractionTimelineAnalyzer.diagnostic_report(result)


def test_fanout_section_is_absent_when_fanout_did_not_run(tmp_path, monkeypatch):
    monkeypatch.setenv('EXTRACTION_TRACE_EVENT_DIR', str(tmp_path))
    _write_event(tmp_path, 'single', _event('single', 1, 'extraction_builder.candidate_mutation'))

    result = ExtractionTimelineAnalyzer.analyze(trace_id='single', raw_trace={}, observations=[], include_raw_outputs=True)

    assert 'extraction_fanout' not in result



def test_evidence_source_summary_names_the_file():
    # ALL-1460: record_evidence writes the file each quote comes from.
    from src.analyzers.extraction_timeline import _source_snapshot_summary

    summary = _source_snapshot_summary({
        "verified_quote": "| abc-1 | 3 | 5 |",
        "chunk_id": "chunk-1",
        "file_id": "6f1c2a9e-5b4d-4c3e-9a8b-7d6e5f4a3b2c",
        "file_name": "Table_S1.xlsx",
        "section": "Sheet1",
    })

    assert summary["file_id"] == "6f1c2a9e-5b4d-4c3e-9a8b-7d6e5f4a3b2c"
    assert summary["file_name"] == "Table_S1.xlsx"
    assert "page" not in summary



def test_dropped_model_written_evidence_is_shown(tmp_path, monkeypatch):
    # ALL-1460: a model-written record naming a file it was never recorded in is dropped.
    monkeypatch.setenv("EXTRACTION_TRACE_EVENT_DIR", str(tmp_path))
    dropped = {"dropped_evidence_records": [{"evidence_record_id": "EV9", "code": "unrecorded_file_evidence"}],
               "count": 1}
    _write_event(tmp_path, "trace-dropped", _event("trace-dropped", 1, "evidence.unrecorded_records_dropped",
                 output_summary={"preview": dropped}))

    timeline = ExtractionTimelineAnalyzer.analyze(
        trace_id="trace-dropped", raw_trace={}, observations=[], include_raw_outputs=True,
    )

    [event] = timeline["dropped_evidence"]["events"]
    assert event["output"]["preview"] == dropped


def test_files_read_of_saved_results_are_shown(tmp_path, monkeypatch):
    monkeypatch.setenv("EXTRACTION_TRACE_EVENT_DIR", str(tmp_path))
    files_read = {"extraction_result_id": "result-1",
                  "files_read": [{"file_id": "file-1", "file_name": "paper.pdf", "role": "main",
                                  "converted_artifact_id": None, "converted_artifact_sha256": None,
                                  "removed": False}]}
    _write_event(tmp_path, "trace-files", _event("trace-files", 1, "extraction.files_read",
                 output_summary={"preview": files_read}))

    timeline = ExtractionTimelineAnalyzer.analyze(
        trace_id="trace-files", raw_trace={}, observations=[], include_raw_outputs=True,
    )

    [event] = timeline["files_read"]["events"]
    assert event["output"]["preview"] == files_read
    # Approved by Chris, 24 Nov 2026 (ALL-1752 / ALL-1460, Option B); replaces the note
    # approved 23 Nov 2026 (decision 5).
    assert timeline["files_read"]["note"] == (
        "For each saved extraction result, the paper files the AI was shown text from while producing it. "
        "The name, main paper or supplement, and the fingerprint of the converted text are recorded when the "
        "AI read the file; removed means the file was no longer in the paper when the result was saved."
    )

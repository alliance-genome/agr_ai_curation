from copy import deepcopy
import json

from src.analyzers.compact_validators import annotate_compact_validator_calls
from src.analyzers.domain_envelopes import DomainEnvelopeTraceAnalyzer
from src.analyzers.tool_calls import ToolCallAnalyzer


def _lookup(request="a", value="EX:1", call_id="lookup"):
    return {"call_id": call_id, "input": {}, "tool_result": {"parsed": {"json_data": {
        "data": [{"id": value}],
        "validator_record_refs": [{"request_id": request, "record_ref": "vr:scope:0",
            "value": value, "source_path": "/data/0", "label": "Example"}],
        "validator_lookup_refs": [{"request_id": request, "lookup_ref": call_id}],
    }}}}


def _decision(request="a"):
    return {"call_id": "finalize", "input": {"result": {"request_id": request,
        "status": "unresolved", "candidates": [{"record_ref": "vr:scope:0"}],
        "components": [{"lookup_ref": "lookup"}]}}, "output": {"status": "accepted"}}


def test_joins_keep_raw_evidence_and_do_not_invent_findings():
    calls = [_lookup(), _decision()]
    original = deepcopy(calls)
    annotate_compact_validator_calls(calls)
    summary = calls[1].pop("compact_validation")[0]
    assert summary["decision_status"] == "unresolved"
    assert [row["status"] for row in summary["references"]] == ["matched", "matched"]
    assert summary["references"][0]["sources"][0]["catalog"]["value"] == "EX:1"
    assert calls == original


def test_foreign_missing_future_and_conflicting_catalogs_stay_explicit():
    for calls, status in [
        ([_lookup("b"), _decision()], "unmatched"),
        ([_decision(), _lookup()], "unmatched"),
        ([_lookup(), _lookup(value="EX:2", call_id="other"), _decision()], "conflicting"),
    ]:
        annotate_compact_validator_calls(calls)
        decision = next(call for call in calls if call["call_id"] == "finalize")
        assert decision["compact_validation"][0]["references"][0]["status"] == status


def test_full_analyzer_connects_function_call_outputs():
    lookup_output = _lookup()["tool_result"]["parsed"]["json_data"]
    lookup_output.update(lookup_status="transient", coverage={"input_cap_skipped": ["omitted"]})
    observations = [{"id": "g1", "type": "GENERATION", "startTime": "2026-09-22T00:00:00Z",
        "output": [{"type": "function_call", "call_id": "lookup", "name": "lookup",
                    "arguments": "{}"}]},
        {"id": "g2", "type": "GENERATION", "startTime": "2026-09-22T00:00:01Z",
         "input": [{"type": "function_call_output", "call_id": "lookup", "output": json.dumps(lookup_output)}],
         "output": [{"type": "function_call", "call_id": "finalize", "name": "finalize_validator_result",
                     "arguments": json.dumps(_decision()["input"])}]}]
    analyzed = ToolCallAnalyzer.extract_tool_calls(observations)
    lookup = next(call for call in analyzed["tool_calls"] if call["call_id"] == "lookup")
    assert lookup["tool_result"]["parsed"]["json_data"] == lookup_output
    decision = next(call for call in analyzed["tool_calls"] if call["call_id"] == "finalize")
    assert decision["compact_validation"][0]["references"][0]["status"] == "matched"


def test_suppression_is_visible_without_fabricating_committed_custom_findings():
    record = {"validator_binding_id": "identity", "reason": "custom_replacement",
              "target": {"object_id": "object-1"}, "state": "replaced"}
    summary = DomainEnvelopeTraceAnalyzer.analyze_payload({"metadata": {
        "suppressed_upstream_validators": [record]}})
    assert summary["summary"]["suppressed_upstream_validator_count"] == 1
    assert summary["summary"]["finding_count"] == 0
    assert summary["suppressed_upstream_validators"][0]["reason"] == "custom_replacement"
    assert DomainEnvelopeTraceAnalyzer.compact(summary)["suppressed_upstream_validators"]


def test_real_tool_json_strings_and_component_lookup_refs_are_joined():
    lookup_output = _lookup()["tool_result"]["parsed"]["json_data"]
    decision = _decision()["input"]["result"]
    decision["components"] = [{"lookup_refs": ["lookup", "missing"]}]
    observations = [
        {"id": "lookup-span", "type": "TOOL", "name": "lookup", "startTime": "2026-09-22T00:00:00Z",
         "input": "{}", "output": json.dumps(lookup_output)},
        {"id": "finalize-span", "type": "TOOL", "name": "finalize_validator_batch_results",
         "startTime": "2026-09-22T00:00:01Z", "input": json.dumps({"results": [decision]}),
         "output": '{"status":"accepted"}'},
    ]
    analyzed = ToolCallAnalyzer.extract_tool_calls(observations)
    annotation = analyzed["tool_calls"][1]["compact_validation"][0]
    assert [row["status"] for row in annotation["references"]] == ["matched", "matched", "unmatched"]
    assert analyzed["tool_calls"][1]["input"] == observations[1]["input"]


def test_duplicate_sdk_observations_do_not_create_false_conflicts():
    duplicate = deepcopy(_lookup())
    duplicate["id"] = "lookup-span"
    duplicate.pop("call_id")
    calls = [_lookup(), duplicate, _decision()]
    annotate_compact_validator_calls(calls)
    joined = calls[2]["compact_validation"][0]["references"][0]
    assert joined["status"] == "matched"
    assert len(joined["sources"]) == 2


def test_original_validator_metadata_links_findings_without_reconstructing_history():
    ref = "validator-result:" + "a" * 64
    snapshot = {"schema_version": 1, "source_envelope_revision": 3, "recorded_order": 2,
        "request": {"private_query": "do not copy into preview"}, "result": {
            "status": "resolved", "validator_binding_id": "gene_identity",
            "target": {"object_id": "object-1", "input_values": {"long": "x" * 1000}},
            "unresolved_questions": ["Confirm background"],
            "output_issues": [], "explanation": "Full original retained elsewhere"}}
    envelope = {"envelope_id": "envelope-1", "domain_pack_id": "gene", "revision": 4,
        "objects": [], "validator_results": {ref: snapshot}, "validation_findings": [
            {"finding_id": "current", "severity": "info", "status": "resolved",
             "details": {"validation_result_ref": ref}},
            {"finding_id": "historical", "severity": "warning", "status": "open", "details": {}},
        ]}
    original = deepcopy(envelope)
    summary = DomainEnvelopeTraceAnalyzer.analyze_payload([envelope, deepcopy(envelope)])
    assert envelope == original
    assert summary["summary"]["validator_result_count"] == 1
    assert summary["envelopes"][0]["validator_result_count"] == 1
    row = summary["validator_results"][0]
    assert row["ref"] == ref and row["source_envelope_revision"] == 3
    assert row["follow_up_question_count"] == 1
    assert row["unresolved_questions"] == ["Confirm background"]
    assert row["recorded_order"] == 2 and row["status"] == "resolved"
    assert row["validator_binding_id"] == "gene_identity" and row["output_complete"] is True
    assert row["target"]["input_values"]["long"].endswith("...")
    assert "request" not in row and "explanation" not in row
    findings = {f["finding_id"]: f for f in summary["validation_findings"]}
    assert findings["current"]["validation_result_ref"] == ref
    assert findings["current"]["original_available"] is True
    assert findings["historical"]["validation_result_ref"] is None
    assert findings["historical"]["original_available"] is False
    assert DomainEnvelopeTraceAnalyzer.compact(summary)["validator_results"] == [row]


def test_original_validator_output_completeness_is_structural_and_missing_is_unknown():
    for issues, complete in [(["missing_results"], False), (None, None)]:
        summary = DomainEnvelopeTraceAnalyzer.analyze_payload({"envelope_id": "env", "objects": [],
            "validator_results": {"ref": {"result": {"status": "resolved", "output_issues": issues}}}})
        assert summary["validator_results"][0]["output_complete"] is complete


def test_external_history_reference_is_visible_without_claiming_inline_body():
    search_summary = {"discovered_count": 91, "displayed_count": 20, "assessed_count": 3,
                      "retained_count": 2, "resolved_count": 0, "search_incomplete": True}
    history = {"artifact_id": "artifact-1", "fact_id": "fact-1", "body_sha256": "body-hash",
               "attempt_id": "attempt-1", "execution_state": "completed", "sequence": 9}
    envelope = {"envelope_id": "env", "objects": [], "validator_results": {
        "validation-fact:fact-1": {"schema_version": 2, "recorded_order": 9,
            "history_ref": history, "original_available": True, "output_complete": True,
            "follow_up_question_count": 1, "review_status": "pending",
            "result": {"status": "unresolved", "validator_binding_id": "binding", "search_summary": search_summary}}}}
    summary = DomainEnvelopeTraceAnalyzer.analyze_payload(envelope)
    row = summary["validator_results"][0]
    assert row["original_available"] is False
    assert row["search_summary"] == search_summary
    assert DomainEnvelopeTraceAnalyzer.compact(summary)["validator_results"] == [row]
    assert row["body_availability"] == "external"
    assert row["body_available_via_authorized_read"] is True
    assert row["review_status"] == "requires_history_read"
    assert row["history_ref"] == history
    assert row["follow_up_question_count"] == 1


def test_single_request_joins_when_request_id_is_omitted_or_mistyped():
    # Single-request TOOL span with omitted or typo request_id uses runtime output request_id
    # while keeping raw input untouched and preserving foreign-request rejection.
    for raw_result in (
        {"status": "unresolved", "candidates": [{"record_ref": "vr:scope:0"}], "components": [{"lookup_ref": "lookup"}]},
        {"request_id": "a-typo", "status": "unresolved", "candidates": [{"record_ref": "vr:scope:0"}],
         "components": [{"lookup_ref": "lookup"}]},
    ):
        finalize = {"call_id": "finalize", "input": {"result": deepcopy(raw_result)},
                    "output": {"status": "accepted", "request_id": "a"}}
        calls = [_lookup("a"), finalize]
        original = deepcopy(calls)
        annotate_compact_validator_calls(calls)
        summary = calls[1].pop("compact_validation")[0]
        assert summary["request_id"] == "a"
        assert [row["status"] for row in summary["references"]] == ["matched", "matched"]
        assert calls == original

        foreign = [_lookup("b"), {"call_id": "finalize", "input": {"result": deepcopy(raw_result)},
                                  "output": {"status": "accepted", "request_id": "a"}}]
        annotate_compact_validator_calls(foreign)
        assert [row["status"] for row in foreign[1]["compact_validation"][0]["references"]] == ["unmatched", "unmatched"]

    # Without a trusted request_id (no input request_id and no finalizer output),
    # TraceReview never guesses across earlier requests' catalogs and tolerates
    # malformed non-string status values without crashing trace extraction.
    lookup_b = _lookup("b", value="EX:2", call_id="lookup-b")
    lookup_b["tool_result"]["parsed"]["json_data"]["validator_record_refs"][0]["record_ref"] = "vr:scope-b:0"
    unscoped_cross = {"call_id": "finalize", "input": {"result": {
        "status": "resolved",
        "candidates": [{"record_ref": "vr:scope:0"}, {"record_ref": "vr:scope-b:0"}],
    }}}
    calls = [_lookup("a"), lookup_b, deepcopy(unscoped_cross)]
    annotate_compact_validator_calls(calls)
    summary = calls[2]["compact_validation"][0]
    assert summary["request_id"] is None
    assert [row["status"] for row in summary["references"]] == ["unmatched", "unmatched"]

    for bad_status in ([], {}):
        malformed_obs = [{
            "id": "g1", "type": "GENERATION", "startTime": "2026-09-22T00:00:00Z",
            "output": [{"type": "function_call", "call_id": "finalize", "name": "finalize_validator_result",
                        "arguments": json.dumps({"result": {
                            "status": bad_status, "candidates": [{"record_ref": "vr:scope:0"}],
                        }})}],
        }]
        analyzed = ToolCallAnalyzer.extract_tool_calls(malformed_obs)
        malformed_summary = analyzed["tool_calls"][0]["compact_validation"][0]
        assert malformed_summary["request_id"] is None
        assert malformed_summary["decision_status"] == bad_status
        assert malformed_summary["references"][0]["status"] == "unmatched"

    # Batch decisions still require explicit per-item request_id and never inherit output request_id.
    batch_call = {"call_id": "finalize-batch",
                  "input": {"results": [{"status": "resolved", "candidates": [{"record_ref": "vr:scope:0"}]}]},
                  "output": {"status": "accepted", "request_id": "a"}}
    batch_calls = [_lookup("a"), batch_call]
    annotate_compact_validator_calls(batch_calls)
    assert "compact_validation" not in batch_calls[1]


def test_prefetched_lookups_in_validator_input_ground_single_turn_decisions_and_preserve_ordering():
    prefetched_payload = {
        "prefetched_lookups": [
            {
                "tool_name": "lookup_tool",
                "query": {"method": "search"},
                "lookup_ref": "prefetch:abc123",
                "result": {
                    "data": [{"id": "EX:42"}],
                    "validator_record_refs": [
                        {"request_id": "a", "record_ref": "vr:scope:0", "value": "EX:42"}
                    ],
                    "validator_lookup_refs": [
                        {"request_id": "a", "lookup_ref": "prefetch:abc123"}
                    ],
                },
            }
        ]
    }
    observations = [
        {
            "id": "gen-val-1",
            "type": "GENERATION",
            "startTime": "2026-09-22T00:00:01Z",
            "input": [{"role": "user", "content": json.dumps(prefetched_payload)}],
            "output": [
                {
                    "type": "function_call",
                    "call_id": "finalize-1",
                    "name": "finalize_validator_result",
                    "arguments": json.dumps(
                        {
                            "result": {
                                "request_id": "a",
                                "status": "resolved",
                                "candidates": [{"record_ref": "vr:scope:0"}],
                                "components": [{"lookup_ref": "prefetch:abc123"}],
                            }
                        }
                    ),
                }
            ],
        }
    ]
    analyzed = ToolCallAnalyzer.extract_tool_calls(observations)
    summary = analyzed["tool_calls"][0]["compact_validation"][0]
    assert summary["request_id"] == "a"
    assert [row["status"] for row in summary["references"]] == ["matched", "matched"]
    assert summary["references"][0]["sources"][0]["source_kind"] == "prefetch"
    assert summary["references"][0]["sources"][0]["source_call_id"] == "prefetch:abc123"
    assert summary["references"][0]["sources"][0]["source_observation_id"] == "gen-val-1"

    # A later prefetch observation must NOT retrospectively ground an earlier decision,
    # and a foreign request_id must remain unmatched.
    early_decision = {
        "call_id": "finalize-early",
        "time": "2026-09-22T00:00:00Z",
        "input": {
            "result": {
                "request_id": "a",
                "status": "resolved",
                "candidates": [{"record_ref": "vr:scope:0"}],
            }
        },
        "output": {"status": "accepted"},
    }
    foreign_decision = {
        "call_id": "finalize-foreign",
        "time": "2026-09-22T00:00:02Z",
        "input": {
            "result": {
                "request_id": "b",
                "status": "resolved",
                "candidates": [{"record_ref": "vr:scope:0"}],
            }
        },
        "output": {"status": "accepted"},
    }
    annotate_compact_validator_calls([early_decision, foreign_decision], observations=observations)
    assert early_decision["compact_validation"][0]["references"][0]["status"] == "unmatched"
    assert foreign_decision["compact_validation"][0]["references"][0]["status"] == "unmatched"

    # Unrelated SPAN observations, nested document.example fields, and other invocations
    # must NEVER ground a validator decision.
    unrelated_observations = [
        {
            "id": "span-doc",
            "type": "SPAN",
            "startTime": "2026-09-22T00:00:00Z",
            "input": prefetched_payload,
        },
        {
            "id": "gen-nested",
            "type": "GENERATION",
            "parentObservationId": "inv-1",
            "startTime": "2026-09-22T00:00:00Z",
            "input": [{"role": "user", "content": json.dumps({"document": {"example": prefetched_payload}})}],
        },
        {
            "id": "gen-other-inv",
            "type": "GENERATION",
            "parentObservationId": "inv-other",
            "startTime": "2026-09-22T00:00:00Z",
            "input": [{"role": "user", "content": json.dumps(prefetched_payload)}],
        },
    ]
    scoped_decision = {
        "id": "gen-nested",
        "call_id": "finalize-scoped",
        "time": "2026-09-22T00:00:05Z",
        "input": {
            "result": {
                "request_id": "a",
                "status": "resolved",
                "candidates": [{"record_ref": "vr:scope:0"}],
            }
        },
        "output": {"status": "accepted"},
    }
    annotate_compact_validator_calls([scoped_decision], observations=unrelated_observations)
    assert scoped_decision["compact_validation"][0]["references"][0]["status"] == "unmatched"

    # Child TOOL under GENERATION (agent_span -> GENERATION -> TOOL) must still ground
    # prefetched references belonging to that same invocation.
    child_tool_observations = [
        {
            "id": "gen-parent",
            "type": "GENERATION",
            "parentObservationId": "agent-span-1",
            "startTime": "2026-09-22T00:00:01Z",
            "input": [{"role": "user", "content": json.dumps(prefetched_payload)}],
            "output": [],
        },
        {
            "id": "tool-child",
            "type": "TOOL",
            "name": "finalize_validator_result",
            "parentObservationId": "gen-parent",
            "startTime": "2026-09-22T00:00:02Z",
            "input": {
                "result": {
                    "request_id": "a",
                    "status": "resolved",
                    "candidates": [{"record_ref": "vr:scope:0"}],
                    "components": [{"lookup_ref": "prefetch:abc123"}],
                }
            },
            "output": {"status": "accepted"},
        },
    ]
    child_analyzed = ToolCallAnalyzer.extract_tool_calls(child_tool_observations)
    child_summary = child_analyzed["tool_calls"][0]["compact_validation"][0]
    assert [row["status"] for row in child_summary["references"]] == ["matched", "matched"]
    assert child_summary["references"][0]["sources"][0]["source_kind"] == "prefetch"

    # A nested inner validator without its own prefetch catalog must NOT inherit an outer invocation's catalog
    # (including when the inner TOOL uses observationId or has unknown ownership).
    nested_observations = [
        {
            "id": "outer-gen",
            "type": "GENERATION",
            "parentObservationId": "outer-span",
            "startTime": "2026-09-22T00:00:01Z",
            "input": [{"role": "user", "content": json.dumps(prefetched_payload)}],
            "output": [],
        },
        {
            "id": "inner-span",
            "type": "SPAN",
            "parentObservationId": "outer-span",
            "startTime": "2026-09-22T00:00:02Z",
        },
        {
            "id": "inner-gen",
            "type": "GENERATION",
            "parentObservationId": "inner-span",
            "startTime": "2026-09-22T00:00:02Z",
            "input": [{"role": "user", "content": json.dumps({"requests": []})}],
            "output": [],
        },
        {
            "observationId": "inner-tool",
            "type": "TOOL",
            "name": "finalize_validator_result",
            "parentObservationId": "inner-gen",
            "startTime": "2026-09-22T00:00:03Z",
            "input": {
                "result": {
                    "request_id": "a",
                    "status": "resolved",
                    "candidates": [{"record_ref": "vr:scope:0"}],
                    "components": [{"lookup_ref": "prefetch:abc123"}],
                }
            },
            "output": {"status": "accepted"},
        },
    ]
    nested_analyzed = ToolCallAnalyzer.extract_tool_calls(nested_observations)
    nested_summary = nested_analyzed["tool_calls"][0]["compact_validation"][0]
    assert [row["status"] for row in nested_summary["references"]] == ["unmatched", "unmatched"]

    # Unknown invocation ownership (no id/parent) must stay unmatched rather than falling back.
    unknown_owner_decision = {
        "call_id": "finalize-unknown",
        "time": "2026-09-22T00:00:05Z",
        "input": {
            "result": {
                "request_id": "a",
                "status": "resolved",
                "candidates": [{"record_ref": "vr:scope:0"}],
            }
        },
        "output": {"status": "accepted"},
    }
    annotate_compact_validator_calls([unknown_owner_decision], observations=observations)
    assert unknown_owner_decision["compact_validation"][0]["references"][0]["status"] == "unmatched"

    # Supported observation ID and parent ID aliases (observationId, observation_id, parentId, parent_id).
    for id_key in ("id", "observationId", "observation_id"):
        gen_alias = [
            {
                id_key: "gen-alias",
                "type": "GENERATION",
                "parentObservationId": "inv-alias",
                "startTime": "2026-09-22T00:00:01Z",
                "input": [{"role": "user", "content": json.dumps(prefetched_payload)}],
                "output": [
                    {
                        "type": "function_call",
                        "call_id": "finalize-alias",
                        "name": "finalize_validator_result",
                        "arguments": json.dumps(
                            {
                                "result": {
                                    "request_id": "a",
                                    "status": "resolved",
                                    "candidates": [{"record_ref": "vr:scope:0"}],
                                    "components": [{"lookup_ref": "prefetch:abc123"}],
                                }
                            }
                        ),
                    }
                ],
            }
        ]
        res = ToolCallAnalyzer.extract_tool_calls(gen_alias)["tool_calls"][0]
        assert res["id"] == "gen-alias"
        assert [row["status"] for row in res["compact_validation"][0]["references"]] == ["matched", "matched"]

    for parent_key in ("parentObservationId", "parentId", "parent_id"):
        sib_alias = [
            {
                "id": "g-sib",
                "type": "GENERATION",
                parent_key: "inv-sib",
                "startTime": "2026-09-22T00:00:01Z",
                "input": [{"role": "user", "content": json.dumps(prefetched_payload)}],
                "output": [],
            },
            {
                "id": "t-sib",
                "type": "TOOL",
                "name": "finalize_validator_result",
                parent_key: "inv-sib",
                "startTime": "2026-09-22T00:00:02Z",
                "input": {
                    "result": {
                        "request_id": "a",
                        "status": "resolved",
                        "candidates": [{"record_ref": "vr:scope:0"}],
                        "components": [{"lookup_ref": "prefetch:abc123"}],
                    }
                },
                "output": {"status": "accepted"},
            },
        ]
        sib_res = ToolCallAnalyzer.extract_tool_calls(sib_alias)["tool_calls"][0]
        assert [row["status"] for row in sib_res["compact_validation"][0]["references"]] == ["matched", "matched"]


def test_langfuse_messages_wrapper_and_openinference_turn_agent_scoping():
    """Real Langfuse observations_v2 GENERATION inputs serialize as JSON strings wrapping
    ``{"messages": [{"role": "user", "content": "..."}], "tools": [...]}`` under
    ``AGENT -> CHAIN(name="turn") -> GENERATION / TOOL`` spans."""
    prefetched_payload = {
        "prefetched_lookups": [
            {
                "tool_name": "lookup_tool",
                "query": {"method": "search_genes_bulk"},
                "lookup_ref": "prefetch:live123",
                "result": {
                    "validator_record_refs": [
                        {"request_id": "req-1", "record_ref": "vr:live:0", "value": "FB:FBgn0000370"}
                    ],
                    "validator_lookup_refs": [
                        {"request_id": "req-1", "lookup_ref": "prefetch:live123"}
                    ],
                },
            }
        ]
    }
    wrapped_input = {
        "messages": [
            {"role": "user", "content": json.dumps(prefetched_payload)},
            {"role": "developer", "content": "Slot contracts"},
        ],
        "tools": [],
    }

    # Test both JSON-encoded string (live Langfuse observations_v2) and parsed dict forms,
    # with observations supplied in reverse order (TOOL/GENERATION before turn/AGENT) to
    # prove graph construction is order-independent, across both 1-turn and 2-turn runs,
    # while sibling AGENT spans under the same outer workflow remain strictly isolated.
    for gen_input in (json.dumps(wrapped_input), wrapped_input):
        observations = [
            {
                "id": "tool-turn1",
                "type": "TOOL",
                "name": "finalize_validator_result",
                "parentObservationId": "turn-1",
                "startTime": "2026-12-09T04:04:06Z",
                "input": json.dumps(
                    {
                        "result": {
                            "request_id": "req-1",
                            "status": "resolved",
                            "candidates": [{"record_ref": "vr:live:0"}],
                            "components": [{"lookup_ref": "prefetch:live123"}],
                        }
                    }
                ),
                "output": json.dumps({"status": "accepted", "request_id": "req-1"}),
            },
            {
                "id": "tool-turn2",
                "type": "TOOL",
                "name": "finalize_validator_result",
                "parentObservationId": "turn-2",
                "startTime": "2026-12-09T04:04:10Z",
                "input": json.dumps(
                    {
                        "result": {
                            "request_id": "req-1",
                            "status": "resolved",
                            "candidates": [{"record_ref": "vr:live:0"}],
                            "components": [{"lookup_ref": "prefetch:live123"}],
                        }
                    }
                ),
                "output": json.dumps({"status": "accepted", "request_id": "req-1"}),
            },
            {
                "id": "tool-sibling-agent",
                "type": "TOOL",
                "name": "finalize_validator_result",
                "parentObservationId": "turn-other",
                "startTime": "2026-12-09T04:04:11Z",
                "input": json.dumps(
                    {
                        "result": {
                            "request_id": "req-1",
                            "status": "resolved",
                            "candidates": [{"record_ref": "vr:live:0"}],
                        }
                    }
                ),
                "output": json.dumps({"status": "accepted", "request_id": "req-1"}),
            },
            {
                "id": "gen-turn1",
                "type": "GENERATION",
                "name": "response",
                "parentObservationId": "turn-1",
                "startTime": "2026-12-09T04:04:05.250Z",
                "input": gen_input,
                "output": [],
            },
            {"id": "turn-1", "type": "CHAIN", "name": "turn", "parentObservationId": "agent-1"},
            {"id": "turn-2", "type": "CHAIN", "name": "turn", "parentObservationId": "agent-1"},
            {"id": "agent-1", "type": "AGENT", "name": "Gene Validation Agent", "parentObservationId": "workflow-1"},
            {"id": "turn-other", "type": "CHAIN", "name": "turn", "parentObservationId": "agent-2"},
            {"id": "agent-2", "type": "AGENT", "name": "Gene Validation Agent", "parentObservationId": "workflow-1"},
            {"id": "workflow-1", "type": "CHAIN", "name": "Agent workflow"},
        ]
        analyzed = ToolCallAnalyzer.extract_tool_calls(observations)["tool_calls"]
        by_id = {tc["id"]: tc for tc in analyzed}

        for matched_id in ("tool-turn1", "tool-turn2"):
            matched = by_id[matched_id]["compact_validation"][0]
            assert [row["status"] for row in matched["references"]] == ["matched", "matched"]
            assert matched["references"][0]["sources"][0]["source_kind"] == "prefetch"
            assert matched["references"][0]["sources"][0]["source_call_id"] == "prefetch:live123"
            assert matched["references"][0]["sources"][0]["source_observation_id"] == "gen-turn1"

        # Sibling AGENT under the same Agent workflow must NOT inherit agent-1's prefetch catalog.
        sibling = by_id["tool-sibling-agent"]["compact_validation"][0]
        assert sibling["references"][0]["status"] == "unmatched"
        assert sibling["references"][0]["sources"] == []

    # Fractional later timestamp ("04:04:10.500Z" > "04:04:10Z") and undated cross-turn
    # generation must NOT retrospectively ground an earlier decision.
    for future_ts in ("2026-12-09T04:04:10.500Z", ""):
        future_obs = [
            {
                "id": "tool-early",
                "type": "TOOL",
                "name": "finalize_validator_result",
                "parentObservationId": "turn-a",
                "startTime": "2026-12-09T04:04:10Z",
                "input": json.dumps(
                    {"result": {"request_id": "req-1", "status": "resolved", "candidates": [{"record_ref": "vr:live:0"}]}}
                ),
                "output": json.dumps({"status": "accepted", "request_id": "req-1"}),
            },
            {
                "id": "gen-later",
                "type": "GENERATION",
                "name": "response",
                "parentObservationId": "turn-b",
                "startTime": future_ts,
                "input": json.dumps(wrapped_input),
                "output": [],
            },
            {"id": "turn-a", "type": "CHAIN", "name": "turn", "parentObservationId": "agent-t"},
            {"id": "turn-b", "type": "CHAIN", "name": "turn", "parentObservationId": "agent-t"},
            {"id": "agent-t", "type": "AGENT", "name": "Gene Validation Agent"},
        ]
        future_res = ToolCallAnalyzer.extract_tool_calls(future_obs)["tool_calls"][0]
        assert future_res["compact_validation"][0]["references"][0]["status"] == "unmatched"

    # Promotion guardrails:
    # (a) CHAIN(name="turn") under non-AGENT parent must NOT promote across sibling turns;
    # (b) non-"turn" CHAIN under AGENT must NOT promote into AGENT;
    # (c) malformed JSON string input degrades cleanly to unmatched;
    # (d) non-user messages inside {"messages": [...]} must not forge provenance.
    negative_cases = [
        # (a) turn under workflow CHAIN (not AGENT)
        [
            {"id": "gen-wf", "type": "GENERATION", "parentObservationId": "turn-wf-1",
             "startTime": "2026-12-09T04:04:05Z", "input": json.dumps(wrapped_input), "output": []},
            {"id": "tool-wf", "type": "TOOL", "name": "finalize_validator_result", "parentObservationId": "turn-wf-2",
             "startTime": "2026-12-09T04:04:06Z",
             "input": json.dumps({"result": {"request_id": "req-1", "status": "resolved", "candidates": [{"record_ref": "vr:live:0"}]}}),
             "output": json.dumps({"status": "accepted", "request_id": "req-1"})},
            {"id": "turn-wf-1", "type": "CHAIN", "name": "turn", "parentObservationId": "wf-chain"},
            {"id": "turn-wf-2", "type": "CHAIN", "name": "turn", "parentObservationId": "wf-chain"},
            {"id": "wf-chain", "type": "CHAIN", "name": "Agent workflow"},
        ],
        # (b) arbitrary non-"turn" CHAIN under AGENT
        [
            {"id": "gen-sub", "type": "GENERATION", "parentObservationId": "subchain-1",
             "startTime": "2026-12-09T04:04:05Z", "input": json.dumps(wrapped_input), "output": []},
            {"id": "tool-sub", "type": "TOOL", "name": "finalize_validator_result", "parentObservationId": "subchain-2",
             "startTime": "2026-12-09T04:04:06Z",
             "input": json.dumps({"result": {"request_id": "req-1", "status": "resolved", "candidates": [{"record_ref": "vr:live:0"}]}}),
             "output": json.dumps({"status": "accepted", "request_id": "req-1"})},
            {"id": "subchain-1", "type": "CHAIN", "name": "subchain", "parentObservationId": "agent-sub"},
            {"id": "subchain-2", "type": "CHAIN", "name": "subchain", "parentObservationId": "agent-sub"},
            {"id": "agent-sub", "type": "AGENT", "name": "Gene Validation Agent"},
        ],
        # (c) malformed JSON string input
        [
            {"id": "gen-bad", "type": "GENERATION", "parentObservationId": "turn-bad",
             "startTime": "2026-12-09T04:04:05Z", "input": "{not-json", "output": []},
            {"id": "tool-bad", "type": "TOOL", "name": "finalize_validator_result", "parentObservationId": "turn-bad",
             "startTime": "2026-12-09T04:04:06Z",
             "input": json.dumps({"result": {"request_id": "req-1", "status": "resolved", "candidates": [{"record_ref": "vr:live:0"}]}}),
             "output": json.dumps({"status": "accepted", "request_id": "req-1"})},
            {"id": "turn-bad", "type": "CHAIN", "name": "turn", "parentObservationId": "agent-bad"},
            {"id": "agent-bad", "type": "AGENT", "name": "Gene Validation Agent"},
        ],
        # (d) assistant message inside {"messages": [...]}
        [
            {"id": "gen-dev", "type": "GENERATION", "parentObservationId": "turn-dev",
             "startTime": "2026-12-09T04:04:05Z",
             "input": json.dumps({"messages": [{"role": "assistant", "content": json.dumps(prefetched_payload)}]}),
             "output": []},
            {"id": "tool-dev", "type": "TOOL", "name": "finalize_validator_result", "parentObservationId": "turn-dev",
             "startTime": "2026-12-09T04:04:06Z",
             "input": json.dumps({"result": {"request_id": "req-1", "status": "resolved", "candidates": [{"record_ref": "vr:live:0"}]}}),
             "output": json.dumps({"status": "accepted", "request_id": "req-1"})},
            {"id": "turn-dev", "type": "CHAIN", "name": "turn", "parentObservationId": "agent-dev"},
            {"id": "agent-dev", "type": "AGENT", "name": "Gene Validation Agent"},
        ],
    ]
    for case_obs in negative_cases:
        res = ToolCallAnalyzer.extract_tool_calls(case_obs)["tool_calls"][0]
        assert res["compact_validation"][0]["references"][0]["status"] == "unmatched"

    # Native datetime timestamps (as emitted by TraceExtractor._normalize_v2_observation):
    # earlier cross-turn matches; 500ms-later same-turn stays unmatched.
    from datetime import datetime, timezone

    dt_earlier = datetime(2026, 12, 9, 4, 4, 5, tzinfo=timezone.utc)
    dt_tool = datetime(2026, 12, 9, 4, 4, 10, tzinfo=timezone.utc)
    dt_later = datetime(2026, 12, 9, 4, 4, 10, 500_000, tzinfo=timezone.utc)
    for gen_parent, gen_dt, expected_status in (
        ("turn-dt-1", dt_earlier, "matched"),
        ("turn-dt-2", dt_later, "unmatched"),
    ):
        dt_obs = [
            {"id": "agent-dt", "type": "AGENT", "name": "Gene Validation Agent", "startTime": dt_earlier},
            {"id": "turn-dt-1", "type": "CHAIN", "name": "turn", "parentObservationId": "agent-dt", "startTime": dt_earlier},
            {"id": "turn-dt-2", "type": "CHAIN", "name": "turn", "parentObservationId": "agent-dt", "startTime": dt_tool},
            {
                "id": "gen-dt",
                "type": "GENERATION",
                "name": "response",
                "parentObservationId": gen_parent,
                "startTime": gen_dt,
                "input": json.dumps(wrapped_input),
                "output": [],
            },
            {
                "id": "tool-dt",
                "type": "TOOL",
                "name": "finalize_validator_result",
                "parentObservationId": "turn-dt-2",
                "startTime": dt_tool,
                "input": json.dumps(
                    {"result": {"request_id": "req-1", "status": "resolved", "candidates": [{"record_ref": "vr:live:0"}]}}
                ),
                "output": json.dumps({"status": "accepted", "request_id": "req-1"}),
            },
        ]
        dt_res = ToolCallAnalyzer.extract_tool_calls(dt_obs)["tool_calls"][0]
        assert dt_res["compact_validation"][0]["references"][0]["status"] == expected_status

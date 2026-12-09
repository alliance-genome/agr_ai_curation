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

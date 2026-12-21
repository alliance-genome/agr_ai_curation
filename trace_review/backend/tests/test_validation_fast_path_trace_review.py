"""TraceReview analyzer tests for validation_fast_path.decision events (KANBAN-2340)."""

from __future__ import annotations

from copy import deepcopy
import json

import pytest

from src.analyzers.compact_validators import extract_fast_path_decisions
from src.analyzers.extraction_timeline import ExtractionTimelineAnalyzer
from src.analyzers.tool_calls import ToolCallAnalyzer


def _fast_path_durable_event(
    *,
    event_id: str,
    request_id: str,
    execution_id: str,
    decision: str,
    candidate_count: int = 2,
    escalation_codes: list[str] | None = None,
    order_disagreement: bool = False,
    winner_ref: str | None = "vr:scope1:0",
    mode: str = "enforce",
    usage: dict[str, int] | None = None,
    latency_ms: int = 420,
    shadow_agreed_with_validator_agent: bool | None = None,
) -> dict:
    payload = {
        "schema_version": 1,
        "mode": mode,
        "provider": "gemini",
        "model": "gemini-decision-2",
        "binding_id": "gene.symbol",
        "rubric_id": "alliance.gene",
        "rubric_version": "alliance-fast-path-v1",
        "rubric_fingerprint": "abc1234567890def",
        "request_id": request_id,
        "execution_id": execution_id,
        "candidate_count": candidate_count,
        "order_count": 2 if decision != "ineligible" else 0,
        "decision": decision,
        "escalation_codes": list(escalation_codes or []),
        "winner_record_ref": winner_ref,
        "selected_reason_code": (
            "selected_official_designation"
            if decision in {"accepted", "shadow_would_accept"}
            else None
        ),
        "scores": {
            "winner_match": 0.99 if decision == "accepted" else 0.70,
            "runner_up_match": 0.02,
            "margin": 0.97,
            "winner_choice": 0.98,
            "max_risk": 0.01,
            "corroboration": None,
            "reason_choice": 0.95,
        },
        "order_disagreement": order_disagreement,
        "candidate_scores": (
            {
                "vr:scope1:0": {"match_min": 0.99, "match_max": 0.99, "conflict_max": 0.01},
                "vr:scope1:1": {"match_min": 0.02, "match_max": 0.02, "conflict_max": 0.90},
            }
            if candidate_count == 2
            else {}
        ),
        "thresholds": {"max_candidates": 5, "min_winner_match": 0.95},
        "latency_ms": latency_ms,
        "usage": usage,
        "provider_request_ids": ["goog-1", "goog-2"] if decision != "ineligible" else [],
    }
    if mode == "shadow":
        payload["shadow_agreed_with_validator_agent"] = shadow_agreed_with_validator_agent
        payload["validator_agent_status"] = "resolved"
    return {
        "schema_version": "extraction_trace_event.v1",
        "event_id": event_id,
        "event_type": "validation_fast_path.decision",
        "trace_id": "trace-fp-test",
        "sequence": 1,
        "timestamp": "2026-12-16T18:00:00Z",
        "output_summary": {"preview": payload, "bounded": True},
        "input_summary": {},
        "validation": {},
        "metadata": {},
    }


def _fast_path_mirrored_observation(**kwargs) -> dict:
    """Build exact mirrored Langfuse shape emitted by extraction_trace_events.py:522-528."""
    durable = _fast_path_durable_event(**kwargs)
    return {
        "id": f"obs-{durable['event_id']}",
        "name": "extraction_trace_event",
        "type": "EVENT",
        "startTime": "2026-12-16T18:00:00Z",
        "metadata": {
            "event_type": "validation_fast_path.decision",
            "event_payload": durable,
        },
    }


def test_compact_validators_and_tool_calls_extract_mirrored_and_redacted_catalog_sources():
    obs_accept = _fast_path_mirrored_observation(
        event_id="evt-1",
        request_id="req-1",
        execution_id="exec-1",
        decision="accepted",
        usage={"input": 800, "cached_input": 200, "cache_write_input": 0, "output": 80},
    )
    obs_ineligible = _fast_path_mirrored_observation(
        event_id="evt-2",
        request_id="req-2",
        execution_id="exec-1",
        decision="ineligible",
        candidate_count=6,
        winner_ref=None,
        escalation_codes=["candidate_count_exceeds_cap"],
    )
    obs_shadow = _fast_path_mirrored_observation(
        event_id="evt-3",
        request_id="req-3",
        execution_id="exec-2",
        decision="shadow_would_accept",
        candidate_count=1,
        mode="shadow",
        shadow_agreed_with_validator_agent=False,
    )
    # Matching tool-call catalog containing sensitive scientific content that MUST be redacted!
    secret_curie = "WB:WBGeneSECRET999"
    secret_symbol = "SENSITIVE_SYMBOL_DO_NOT_LEAK"
    secret_quote = "CONFIDENTIAL_PAPER_EXCERPT_XYZ"
    tool_calls = [
        {
            "call_id": "call-lookup-1",
            "output": {
                "validator_record_refs": [
                    {
                        "request_id": "req-1",
                        "record_ref": "vr:scope1:0",
                        "lookup_ref": "vl:scope1:0",
                        "tool_name": "agr_curation_query",
                        "method": "search_genes",
                        "outcome": "ambiguous",
                        "value": secret_curie,
                        "label": secret_symbol,
                        "details": {"quote": secret_quote},
                    }
                ]
            },
        }
    ]

    # Duplicate event_id (mirrored + direct durable) must deduplicate cleanly.
    durable_dup = _fast_path_durable_event(
        event_id="evt-1",
        request_id="req-1",
        execution_id="exec-1",
        decision="accepted",
    )
    decisions = extract_fast_path_decisions(
        [obs_accept, durable_dup, obs_ineligible, obs_shadow],
        tool_calls=tool_calls,
    )
    assert len(decisions) == 3

    # Verify raw decision statuses are preserved (never collapsed to "escalated").
    by_req = {d["request_id"]: d for d in decisions}
    assert by_req["req-1"]["decision"] == "accepted"
    assert by_req["req-1"]["decision_status"] == "accepted"
    assert by_req["req-2"]["decision"] == "ineligible"
    assert by_req["req-2"]["decision_status"] == "ineligible"
    assert by_req["req-3"]["decision"] == "shadow_would_accept"
    assert by_req["req-3"]["decision_status"] == "shadow_would_accept"
    assert by_req["req-3"]["shadow_agreed_with_validator_agent"] is False
    assert by_req["req-3"]["validator_agent_status"] == "resolved"

    # Verify /candidate_scores/{ref} path (keyed by ref, not index).
    refs = by_req["req-1"]["references"]
    assert len(refs) == 2
    assert refs[0]["role"] == "selected"
    assert refs[0]["decision_path"] == "/winner_record_ref"
    assert refs[0]["status"] == "matched"
    assert refs[0]["sources"][0]["source_call_id"] == "call-lookup-1"
    assert refs[0]["sources"][0]["catalog_refs"]["record_ref"] == "vr:scope1:0"
    assert refs[1]["role"] == "assessed"
    assert refs[1]["decision_path"] == "/candidate_scores/vr:scope1:1"

    # Verify ZERO raw catalog scientific fields leak into extract_fast_path_decisions output!
    serialized = json.dumps(decisions)
    assert secret_curie not in serialized
    assert secret_symbol not in serialized
    assert secret_quote not in serialized
    assert '"catalog"' not in serialized

    tool_calls_view = ToolCallAnalyzer.extract_tool_calls([obs_accept])
    assert "fast_path_decisions" in tool_calls_view
    assert len(tool_calls_view["fast_path_decisions"]) == 1
    assert tool_calls_view["total_count"] == 0


@pytest.mark.parametrize("usage", [None, {"input": 400, "output": 40}])
def test_fast_path_timeline_requires_complete_usage_for_all_eligible_items(usage):
    complete = {"input": 800, "cached_input": 200, "cache_write_input": 0, "output": 80}
    observations = [
        _fast_path_mirrored_observation(
            event_id=f"evt-{i}",
            request_id=f"req-{i}",
            execution_id="exec-mix",
            decision="accepted",
            usage=part,
        )
        for i, part in enumerate([usage, complete])
    ]
    timeline = ExtractionTimelineAnalyzer.analyze(
        trace_id="trace-fp-test", raw_trace={"name": "test"}, observations=observations,
    )
    assert timeline["validation_fast_path"]["usage"] is None


def test_extraction_timeline_unwraps_mirrored_and_local_events_and_deduplicates(tmp_path, monkeypatch):
    monkeypatch.setenv("EXTRACTION_TRACE_EVENT_DIR", str(tmp_path))

    # Write local durable copy of evt-accept to verify mirrored + local deduplication!
    local_accept = _fast_path_durable_event(
        event_id="evt-accept",
        request_id="req-a",
        execution_id="exec-mix",
        decision="accepted",
        candidate_count=2,
        usage={"input": 800, "cached_input": 100, "cache_write_input": 0, "output": 70},
        latency_ms=400,
    )
    (tmp_path / "trace-fp-test.jsonl").write_text(json.dumps(local_accept) + "\n", encoding="utf-8")

    obs_accept = _fast_path_mirrored_observation(
        event_id="evt-accept",
        request_id="req-a",
        execution_id="exec-mix",
        decision="accepted",
        candidate_count=2,
        usage={"input": 800, "cached_input": 100, "cache_write_input": 0, "output": 70},
        latency_ms=400,
    )
    obs_escalate = _fast_path_mirrored_observation(
        event_id="evt-esc",
        request_id="req-b",
        execution_id="exec-mix",
        decision="escalated",
        candidate_count=3,
        escalation_codes=["winner_order_disagreement"],
        order_disagreement=True,
        winner_ref=None,
        usage={"input": 900, "cached_input": 150, "cache_write_input": 0, "output": 80},
        latency_ms=500,
    )
    obs_ineligible = _fast_path_mirrored_observation(
        event_id="evt-inelig",
        request_id="req-c",
        execution_id="exec-single",
        decision="ineligible",
        candidate_count=6,
        escalation_codes=["candidate_count_exceeds_cap"],
        winner_ref=None,
        usage=None,
        latency_ms=0,
    )
    obs_shadow_agree = _fast_path_mirrored_observation(
        event_id="evt-shadow-ok",
        request_id="req-d",
        execution_id="exec-shadow",
        decision="shadow_would_accept",
        candidate_count=1,
        mode="shadow",
        shadow_agreed_with_validator_agent=True,
        usage={"input": 500, "cached_input": 50, "cache_write_input": 0, "output": 40},
        latency_ms=300,
    )
    obs_shadow_disagree = _fast_path_mirrored_observation(
        event_id="evt-shadow-diff",
        request_id="req-e",
        execution_id="exec-shadow",
        decision="shadow_would_accept",
        candidate_count=1,
        mode="shadow",
        shadow_agreed_with_validator_agent=False,
        usage={"input": 500, "cached_input": 50, "cache_write_input": 0, "output": 40},
        latency_ms=200,
    )

    timeline = ExtractionTimelineAnalyzer.analyze(
        trace_id="trace-fp-test",
        raw_trace={"name": "test"},
        observations=[
            obs_accept,
            deepcopy(obs_accept),
            obs_escalate,
            obs_ineligible,
            obs_shadow_agree,
            obs_shadow_disagree,
        ],
    )
    assert "validation_fast_path" in timeline
    fp = timeline["validation_fast_path"]
    assert fp["event_count"] == 5
    assert fp["eligible_count"] == 4
    assert fp["ineligible_count"] == 1
    assert fp["accepted_count"] == 1
    assert fp["escalated_count"] == 1
    assert fp["shadow_would_accept_count"] == 2
    assert fp["shadow_agreement_count"] == 1
    assert fp["shadow_disagreement_count"] == 1
    assert fp["order_disagreement_count"] == 1
    assert fp["mixed_batch_execution_count"] == 1
    assert fp["escalation_reason_counts"] == {
        "winner_order_disagreement": 1,
        "candidate_count_exceeds_cap": 1,
    }
    assert fp["candidate_count_distribution"] == {"2": 1, "3": 1, "6": 1, "1": 2}
    assert fp["latency_ms_total"] == 1400
    assert fp["usage"] == {"input": 2700, "cached_input": 350, "cache_write_input": 0, "output": 230}

    diag = ExtractionTimelineAnalyzer.diagnostic_report(timeline)
    assert diag["validation_fast_path"] == fp


def test_extract_fast_path_decisions_matches_inline_reference_sources_with_empty_tool_calls():
    secret_value = "FB:FBalSECRET_DO_NOT_LEAK"
    secret_label = "SENSITIVE_ALLELE_SYMBOL"
    obs = _fast_path_mirrored_observation(
        event_id="evt-inline-1",
        request_id="req-inline",
        execution_id="exec-inline",
        decision="accepted",
        candidate_count=2,
        winner_ref="vr:scope1:0",
    )
    obs["metadata"]["event_payload"]["output_summary"]["preview"]["reference_sources"] = {
        "vr:scope1:0": [
            {
                "tool_name": "agr_curation_query",
                "method": "search_genes",
                "lookup_status": "ambiguous",
                # Extra untrusted keys must be stripped by the strict allowlist!
                "value": secret_value,
                "label": secret_label,
            }
        ],
        "vr:scope1:1": [
            {
                "tool_name": "agr_curation_query",
                "method": "search_genes",
                "lookup_status": "ambiguous",
            }
        ],
    }

    # Even with tool_calls=[], fully accepted fast-path items resolve as "matched"!
    decisions = extract_fast_path_decisions([obs], tool_calls=[])
    assert len(decisions) == 1
    refs = {r["reference"]: r for r in decisions[0]["references"]}
    assert refs["vr:scope1:0"]["status"] == "matched"
    assert refs["vr:scope1:0"]["sources"] == [
        {
            "source_kind": "validation_fast_path_lookup",
            "lookup_metadata": {
                "tool_name": "agr_curation_query",
                "method": "search_genes",
                "lookup_status": "ambiguous",
            },
        }
    ]
    assert refs["vr:scope1:1"]["status"] == "matched"
    serialized = json.dumps(decisions)
    assert secret_value not in serialized
    assert secret_label not in serialized

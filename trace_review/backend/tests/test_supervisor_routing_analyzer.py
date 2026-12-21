"""Tests for DirectContinueResponse extraction in SupervisorRoutingAnalyzer."""

import json

from src.analyzers.supervisor_routing import SupervisorRoutingAnalyzer


def test_supervisor_routing_extracts_direct_continue_response_from_openai_responses_output():
    structured_payload = {
        "answer": (
            "The larval arrest phenotype appears in Results, while rearing conditions "
            "appear separately in Materials and methods."
        ),
        "selected_evidence_record_ids": ["ev-results-p3", "ev-methods-p2"],
        "include_saved_values": False,
    }
    observations = [
        {
            "id": "obs-agent",
            "type": "AGENT",
            "name": "Direct Chat Supervisor Review Response",
            "parentObservationId": None,
            "output": None,
        },
        {
            "id": "obs-turn",
            "type": "SPAN",
            "name": "turn",
            "parentObservationId": "obs-agent",
            "output": None,
        },
        {
            "id": "obs-gen",
            "type": "GENERATION",
            "name": "response",
            "parentObservationId": "obs-turn",
            "startTime": "2026-12-21T10:00:00Z",
            "model": "gpt-test",
            "output": json.dumps(
                {
                    "id": "resp_1",
                    "output": [
                        {
                            "type": "message",
                            "role": "assistant",
                            "content": [
                                {
                                    "type": "output_text",
                                    "text": json.dumps(structured_payload),
                                }
                            ],
                        }
                    ],
                }
            ),
        },
    ]

    result = SupervisorRoutingAnalyzer.analyze(observations)

    assert result["found"] is True
    assert result["metadata"]["destination"] == "continue_review"
    assert result["metadata"]["phase_name"] == "Direct Chat Supervisor Review Response"
    assert len(result["direct_continue_responses"]) == 1
    entry = result["direct_continue_responses"][0]
    assert entry["observation_id"] == "obs-gen"
    assert entry["phase_name"] == "Direct Chat Supervisor Review Response"
    assert entry["model"] == "gpt-test"
    assert entry["answer"] == structured_payload["answer"]
    assert entry["selected_evidence_record_ids"] == ["ev-results-p3", "ev-methods-p2"]
    assert entry["include_saved_values"] is False


def test_supervisor_routing_preserves_distinct_direct_continue_responses_with_saved_values_flag():
    observations = [
        {
            "id": "obs-1",
            "type": "GENERATION",
            "name": "Direct Chat Supervisor Review Response",
            "startTime": "2026-12-21T10:00:00Z",
            "model": "gpt-test",
            "output": {
                "answer": "Here is the requested quote.",
                "selected_evidence_record_ids": ["ev-1"],
                "include_saved_values": False,
            },
        },
        {
            "id": "obs-2",
            "type": "GENERATION",
            "name": "Direct Chat Supervisor Review Response",
            "startTime": "2026-12-21T10:01:00Z",
            "model": "gpt-test",
            "output": {
                "answer": "Here are the full saved records as requested.",
                "selected_evidence_record_ids": [],
                "include_saved_values": True,
            },
        },
    ]

    result = SupervisorRoutingAnalyzer.analyze(observations)

    assert result["found"] is True
    assert len(result["direct_continue_responses"]) == 2
    assert result["direct_continue_responses"][0]["selected_evidence_record_ids"] == ["ev-1"]
    assert result["direct_continue_responses"][0]["include_saved_values"] is False
    assert result["direct_continue_responses"][1]["selected_evidence_record_ids"] == []
    assert result["direct_continue_responses"][1]["include_saved_values"] is True

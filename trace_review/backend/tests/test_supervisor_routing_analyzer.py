"""Tests for supervisor routing and direct-chat extraction in TraceReview."""

import json
from datetime import datetime, timezone

import pytest

from src.analyzers.supervisor_routing import SupervisorRoutingAnalyzer
from src.api.traces import ALL_VIEWS, _compact_trace_bundle
from src.services.trace_analysis import build_trace_cache_entry


def _message_items(structured_payload: dict) -> list[dict]:
    return [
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
    ]


@pytest.mark.parametrize("action", ["continue_review", "new_extraction"])
def test_direct_chat_action_from_nested_sdk_generation(action):
    payload = {"action": action, "explanation": "The supervisor's original explanation."}
    observations = [
        {"id": "agent", "name": "Direct Chat Supervisor Intent", "type": "AGENT"},
        {"id": "turn", "parentObservationId": "agent", "name": "turn", "type": "SPAN"},
        {
            "id": "decision",
            "parentObservationId": "turn",
            "type": "GENERATION",
            "name": "response",
            "startTime": "2026-12-21T10:00:00Z",
            "model": "intent-model",
            "output": json.dumps({"output": _message_items(payload)}),
        },
    ]

    result = SupervisorRoutingAnalyzer.analyze(observations)

    assert result["found"] is True
    assert result["metadata"]["destination"] == action
    assert result["immediate_response"] is None
    assert result["direct_continue_responses"] == []
    assert result["direct_chat_actions"] == [{
        "observation_id": "decision",
        "observation_name": "response",
        "phase_name": "Direct Chat Supervisor Intent",
        "timestamp": "2026-12-21T10:00:00Z",
        "model": "intent-model",
        **payload,
    }]


@pytest.mark.parametrize(
    "phase, payload",
    [
        ("Other Agent", {"action": "continue_review", "explanation": "Unrelated output"}),
        ("Direct Chat Supervisor Intent", {"action": "unknown", "explanation": "Unknown action"}),
        ("Direct Chat Supervisor Intent", {"action": [], "explanation": "Malformed action"}),
        ("Direct Chat Supervisor Intent", {"action": "new_extraction", "explanation": None}),
        ("Direct Chat Supervisor Intent", {"action": "continue_review", "explanation": "", "extra": 1}),
    ],
)
def test_direct_chat_action_requires_intent_phase_and_typed_fields(phase, payload):
    observation = {"type": "GENERATION", "name": phase, "output": _message_items(payload)}
    assert SupervisorRoutingAnalyzer.analyze([observation])["found"] is False


@pytest.mark.parametrize(
    "output_format",
    ["wrapped_json", "wrapped_dict", "sdk_array", "sdk_array_json"],
)
def test_supervisor_routing_extracts_direct_continue_response_from_sdk_representations(
    output_format,
):
    structured_payload = {
        "answer": (
            "The larval arrest phenotype appears in Results, while rearing conditions "
            "appear separately in Materials and methods."
        ),
        "selected_quote_handles": ["Q2-23aca0de93ac", "Q1-929a001bc51e"],
        "include_saved_values": False,
    }
    items = _message_items(structured_payload)
    if output_format == "wrapped_json":
        obs_output = json.dumps({"id": "resp_1", "output": items})
    elif output_format == "wrapped_dict":
        obs_output = {"id": "resp_1", "output": items}
    elif output_format == "sdk_array":
        obs_output = items
    else:
        obs_output = json.dumps(items)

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
            "output": obs_output,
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
    assert entry["selected_quote_handles"] == ["Q2-23aca0de93ac", "Q1-929a001bc51e"]
    assert entry["include_saved_values"] is False


def test_direct_chat_orders_actions_and_responses_by_time():
    observations = [
        {
            "id": "obs-1",
            "type": "GENERATION",
            "name": "Direct Chat Supervisor Review Response",
            "startTime": "2026-12-21T10:00:30Z",
            "model": "gpt-test",
            "output": {
                "answer": "Here is the requested quote.",
                "selected_quote_handles": ["Q1-929a001bc51e"],
                "include_saved_values": False,
            },
        },
        {
            "id": "obs-2",
            "type": "GENERATION",
            "name": "Direct Chat Supervisor Review Response",
            "startTime": "2026-12-21T10:01:30Z",
            "model": "gpt-test",
            "output": {
                "answer": "Here are the full saved records as requested.",
                "selected_quote_handles": [],
                "include_saved_values": True,
            },
        },
    ]

    for index in range(2):
        observations.append({
            "id": f"intent-{index}",
            "type": "GENERATION",
            "name": "Direct Chat Supervisor Intent",
            "startTime": datetime(2026, 12, 21, 10, index, tzinfo=timezone.utc),
            "output": {"action": "continue_review", "explanation": f"Reason {index}"},
        })

    result = SupervisorRoutingAnalyzer.analyze(list(reversed(observations)))

    assert result["found"] is True
    assert [item["explanation"] for item in result["direct_chat_actions"]] == ["Reason 0", "Reason 1"]
    assert result["immediate_response"] == observations[1]["output"]["answer"]
    assert len(result["direct_continue_responses"]) == 2
    assert result["direct_continue_responses"][0]["selected_quote_handles"] == ["Q1-929a001bc51e"]
    assert result["direct_continue_responses"][0]["include_saved_values"] is False
    assert result["direct_continue_responses"][1]["selected_quote_handles"] == []
    assert result["direct_continue_responses"][1]["include_saved_values"] is True


def test_new_extraction_after_a_response_keeps_the_earlier_answer_out_of_the_summary():
    observations = [
        {
            "id": "intent",
            "type": "AGENT",
            "name": "Direct Chat Supervisor Intent",
            "startTime": datetime(2026, 12, 21, 10, 1, tzinfo=timezone.utc),
            "output": {"action": "new_extraction", "explanation": "Start over."},
        },
        {
            "id": "response",
            "type": "GENERATION",
            "name": "Direct Chat Supervisor Review Response",
            "startTime": "2026-12-21T11:00:00+01:00",
            "output": {"answer": "Prior answer", "selected_quote_handles": [], "include_saved_values": False},
        },
    ]

    result = SupervisorRoutingAnalyzer.analyze(observations)

    assert result["metadata"]["destination"] == "new_extraction"
    assert result["immediate_response"] is None
    assert result["direct_continue_responses"][0]["answer"] == "Prior answer"


def test_repeated_intent_preserves_chronology_and_latest_summary_in_either_input_order():
    intent = {
        "id": "intent-0",
        "type": "GENERATION",
        "name": "Direct Chat Supervisor Intent",
        "startTime": "2026-12-21T10:00:00Z",
        "model": "gpt-test",
        "output": {"action": "new_extraction", "explanation": "Start over."},
    }
    observations = [
        intent,
        {
            **intent,
            "id": "intent-1",
            "startTime": "2026-12-21T10:01:00Z",
            "output": {"action": "continue_review", "explanation": "Discuss saved results."},
        },
        {
            "id": "response",
            "type": "GENERATION",
            "name": "Direct Chat Supervisor Review Response",
            "startTime": "2026-12-21T10:01:30Z",
            "model": "gpt-test",
            "output": {"answer": "Prior answer", "selected_quote_handles": [], "include_saved_values": False},
        },
        {**intent, "id": "intent-2", "startTime": "2026-12-21T10:02:00Z"},
    ]

    result = SupervisorRoutingAnalyzer.analyze(observations)

    assert result == SupervisorRoutingAnalyzer.analyze(list(reversed(observations)))
    assert [item["observation_id"] for item in result["direct_chat_actions"]] == [
        "intent-0", "intent-1", "intent-2",
    ]
    (response,) = result["direct_continue_responses"]
    assert response["observation_id"] == "response"
    assert response["answer"] == "Prior answer"
    assert result["metadata"]["destination"] == "new_extraction"
    assert result["immediate_response"] is None


def test_direct_chat_deduplicates_only_repeated_observation_ids():
    response = {
        "type": "GENERATION",
        "name": "Direct Chat Supervisor Review Response",
        "output": {"answer": "Same answer", "selected_quote_handles": [], "include_saved_values": False},
    }
    observations = [{**response, "id": obs_id} for obs_id in ("first", "first", "second", None, None)]

    result = SupervisorRoutingAnalyzer.analyze(observations)

    assert [item["observation_id"] for item in result["direct_continue_responses"]] == [
        "first", "second", None, None,
    ]


def test_build_trace_cache_entry_and_api_expose_supervisor_routing():
    structured_payload = {
        "answer": "Page 3 reports larval arrest; Page 2 describes the rearing conditions.",
        "selected_quote_handles": ["Q2-23aca0de93ac", "Q1-929a001bc51e"],
        "include_saved_values": False,
    }
    observations = [
        {
            "id": "obs-agent",
            "type": "AGENT",
            "name": "Direct Chat Supervisor Review Response",
            "parentObservationId": None,
            "startTime": "2026-12-21T10:00:00Z",
            "endTime": "2026-12-21T10:00:01Z",
            "output": None,
        },
        {
            "id": "obs-gen",
            "type": "GENERATION",
            "name": "response",
            "parentObservationId": "obs-agent",
            "startTime": "2026-12-21T10:00:00Z",
            "endTime": "2026-12-21T10:00:01Z",
            "model": "gpt-test",
            "output": _message_items(structured_payload),
        },
        {
            "id": "obs-intent",
            "type": "GENERATION",
            "name": "Direct Chat Supervisor Intent",
            "startTime": "2026-12-21T09:59:59Z",
            "endTime": "2026-12-21T10:00:00Z",
            "model": "intent-model",
            "output": _message_items({"action": "continue_review", "explanation": "Discuss saved results."}),
        },
    ]
    trace_data = {
        "trace_id_short": "trace123",
        "raw_trace": {
            "id": "trace1234567890",
            "name": "chat: show quote",
            "input": {"query": "Show the quote for larval arrest"},
            "output": {"response": structured_payload["answer"]},
            "metadata": {},
            "timestamp": "2026-12-21T10:00:00Z",
        },
        "observations": observations,
        "scores": [],
        "domain_envelope_analysis": {"present": False, "envelopes": []},
        "metadata": {
            "trace_name": "chat: show quote",
            "duration_seconds": 1.0,
            "total_cost": 0.001,
            "total_tokens": 100,
            "observation_count": len(observations),
            "score_count": 0,
            "timestamp": "2026-12-21T10:00:00Z",
        },
    }

    cache_entry = build_trace_cache_entry(
        "trace1234567890",
        trace_data,
        effective_source="local",
    )

    assert "supervisor_routing" in ALL_VIEWS
    routing = cache_entry["analysis"]["supervisor_routing"]
    assert routing["found"] is True
    (action,) = routing["direct_chat_actions"]
    (response,) = routing["direct_continue_responses"]
    assert action["action"] == "continue_review"
    assert action["explanation"] == "Discuss saved results."
    assert action["timestamp"] < response["timestamp"]
    assert response["answer"] == routing["immediate_response"] == structured_payload["answer"]
    assert "answer" not in action and "explanation" not in response
    assert response["selected_quote_handles"] == ["Q2-23aca0de93ac", "Q1-929a001bc51e"]
    assert response["include_saved_values"] is False

    bundle = _compact_trace_bundle(
        "trace1234567890",
        {"id": "trace1234567890", "name": "chat: show quote"},
        cache_entry,
    )
    assert bundle["analyzer_outputs"]["supervisor_routing"] == routing


def test_supervisor_routing_ignores_non_routing_json_with_dict_actor():
    non_routing_payload = {
        "artifact_id": "artifact",
        "actor": {"type": "agent", "id": "reviewer"},
        "anchor": {"target_id": "field", "suffix": []},
    }
    observations = [
        {
            "id": "obs-non-routing",
            "type": "GENERATION",
            "name": "response",
            "startTime": "2026-12-21T10:00:00Z",
            "endTime": "2026-12-21T10:00:01Z",
            "model": "gpt-test",
            "output": _message_items(non_routing_payload),
        }
    ]

    result = SupervisorRoutingAnalyzer.analyze(observations)
    assert result["found"] is False
    assert result.get("direct_continue_responses", []) == []

    trace_data = {
        "trace_id_short": "trace999",
        "raw_trace": {
            "id": "trace999000111",
            "name": "review-assessment",
            "input": {"query": "review"},
            "output": {"response": "done"},
            "metadata": {},
            "timestamp": "2026-12-21T10:00:00Z",
        },
        "observations": observations,
        "scores": [],
        "domain_envelope_analysis": {"present": False, "envelopes": []},
        "metadata": {
            "trace_name": "review-assessment",
            "duration_seconds": 1.0,
            "total_cost": 0.001,
            "total_tokens": 50,
            "observation_count": 1,
            "score_count": 0,
            "timestamp": "2026-12-21T10:00:00Z",
        },
    }
    cache_entry = build_trace_cache_entry(
        "trace999000111",
        trace_data,
        effective_source="local",
    )
    assert cache_entry["analysis"]["supervisor_routing"]["found"] is False


@pytest.mark.parametrize(
    "payload",
    [
        {"actor": None, "destination": "direct_response"},
        {"actor": "supervisor", "routing_plan": None},
    ],
)
def test_supervisor_routing_rejects_null_actor_and_null_routing_plan_without_crashing(
    payload,
):
    observations = [
        {
            "id": "obs-null-fields",
            "type": "GENERATION",
            "name": "response",
            "startTime": "2026-12-21T10:00:00Z",
            "endTime": "2026-12-21T10:00:01Z",
            "model": "gpt-test",
            "output": _message_items(payload),
        }
    ]

    result = SupervisorRoutingAnalyzer.analyze(observations)
    assert result["found"] is False

    trace_data = {
        "trace_id_short": "tracenull",
        "raw_trace": {
            "id": "tracenull000111",
            "name": "null-field-check",
            "input": {"query": "check"},
            "output": {"response": "ok"},
            "metadata": {},
            "timestamp": "2026-12-21T10:00:00Z",
        },
        "observations": observations,
        "scores": [],
        "domain_envelope_analysis": {"present": False, "envelopes": []},
        "metadata": {
            "trace_name": "null-field-check",
            "duration_seconds": 1.0,
            "total_cost": 0.001,
            "total_tokens": 50,
            "observation_count": 1,
            "score_count": 0,
            "timestamp": "2026-12-21T10:00:00Z",
        },
    }
    cache_entry = build_trace_cache_entry(
        "tracenull000111",
        trace_data,
        effective_source="local",
    )
    assert cache_entry["analysis"]["supervisor_routing"]["found"] is False


@pytest.mark.parametrize("reverse_order", [False, True])
def test_supervisor_routing_preserves_datetime_chronology_for_initial_and_final_selection(
    reverse_order,
):
    t1 = datetime(2026, 12, 21, 10, 0, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 12, 21, 10, 1, 0, tzinfo=timezone.utc)
    t3 = datetime(2026, 12, 21, 10, 2, 0, tzinfo=timezone.utc)
    t4 = datetime(2026, 12, 21, 10, 3, 0, tzinfo=timezone.utc)
    initial_plan = {
        "needs_pdf": True,
        "ontologies_needed": ["chemical"],
        "entities_to_lookup": ["uridine", "cytidine"],
        "execution_order": ["pdf_extraction", "chemical_ontology"],
    }

    observations = [
        {
            "id": "obs-direct-intent",
            "type": "GENERATION",
            "name": "Direct Chat Supervisor Intent",
            "startTime": t1,
            "output": {"action": "new_extraction", "explanation": "Fresh extraction requested."},
        },
        {
            "id": "obs-init-none",
            "type": "GENERATION",
            "name": "supervisor-no-ts",
            "startTime": None,
            "model": "gpt-test",
            "output": {
                "raw": json.dumps(
                    {
                        "actor": "supervisor",
                        "destination": "pdf_extraction",
                        "reasoning": "Missing timestamp should not beat t1",
                    }
                )
            },
        },
        {
            "id": "obs-init-1",
            "type": "GENERATION",
            "name": "supervisor-earliest",
            "startTime": t1,
            "model": "gpt-test",
            "output": {
                "raw": json.dumps(
                    {
                        "actor": "supervisor",
                        "destination": "pdf_extraction",
                        "reasoning": "Earliest initial routing",
                        "routing_plan": initial_plan,
                    }
                )
            },
        },
        {
            "id": "obs-init-2",
            "type": "GENERATION",
            "name": "supervisor-later",
            "startTime": t2,
            "model": "gpt-test",
            "output": {
                "raw": json.dumps(
                    {
                        "actor": "supervisor",
                        "destination": "pdf_extraction",
                        "reasoning": "Later supervisor routing",
                        "routing_plan": {"entities_to_lookup": ["guanosine"]},
                    }
                )
            },
        },
        {
            "id": "obs-synth-1",
            "type": "GENERATION",
            "name": "synthesis-earlier",
            "startTime": t3,
            "model": "gpt-test",
            "output": {
                "raw": json.dumps(
                    {
                        "actor": "synthesis_agent",
                        "destination": "direct_response",
                        "final_response": "Earlier synthesis",
                    }
                )
            },
        },
        {
            "id": "obs-synth-2",
            "type": "GENERATION",
            "name": "synthesis-latest",
            "startTime": t4,
            "model": "gpt-test",
            "output": {
                "raw": json.dumps(
                    {
                        "actor": "synthesis_agent",
                        "destination": "direct_response",
                        "final_response": "Latest synthesis",
                    }
                )
            },
        },
    ]
    if reverse_order:
        observations = list(reversed(observations))

    result = SupervisorRoutingAnalyzer.analyze(observations)

    assert result["found"] is True
    assert result["reasoning"] == "Earliest initial routing"
    assert result["routing_plan"] == initial_plan
    assert result["direct_chat_actions"][0]["action"] == "new_extraction"
    assert result["final_synthesis"]["final_response"] == "Latest synthesis"

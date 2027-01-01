"""Unit tests for Validation Review guardrails, loop caps, and instruction boundaries."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from src.lib.flows.executor import _build_flow_step_instruction_prefix
from src.lib.openai_agents.config import (
    get_validation_review_followup_max_turns,
    get_validation_review_max_followup_rounds,
    get_validation_review_max_repeated_tool_calls,
)
from src.lib.openai_agents.evidence_summary import (
    extract_evidence_records_from_structured_result,
)
from src.lib.validation_review import admission, continuation, flow_outcome, reviewer
from src.lib.validation_review.decisions import ReviewContext
from src.lib.validation_review.observations import Observations, observation_scope, record_tool
from src.lib.validation_review.protocol import REVIEW_PROTOCOL
from src.lib.validation_history.store import HistoryScope


def test_new_validation_review_loop_limit_getters_defaults_and_validation(monkeypatch):
    for name in (
        "VALIDATION_REVIEW_FOLLOWUP_MAX_TURNS",
        "VALIDATION_REVIEW_MAX_FOLLOWUP_ROUNDS",
        "VALIDATION_REVIEW_MAX_REPEATED_TOOL_CALLS",
    ):
        monkeypatch.delenv(name, raising=False)

    assert get_validation_review_followup_max_turns() == 8
    assert get_validation_review_max_followup_rounds() == 3
    assert get_validation_review_max_repeated_tool_calls() == 3

    monkeypatch.setenv("VALIDATION_REVIEW_FOLLOWUP_MAX_TURNS", "5")
    monkeypatch.setenv("VALIDATION_REVIEW_MAX_FOLLOWUP_ROUNDS", "2")
    monkeypatch.setenv("VALIDATION_REVIEW_MAX_REPEATED_TOOL_CALLS", "4")
    assert get_validation_review_followup_max_turns() == 5
    assert get_validation_review_max_followup_rounds() == 2
    assert get_validation_review_max_repeated_tool_calls() == 4

    for name, getter in (
        ("VALIDATION_REVIEW_FOLLOWUP_MAX_TURNS", get_validation_review_followup_max_turns),
        ("VALIDATION_REVIEW_MAX_FOLLOWUP_ROUNDS", get_validation_review_max_followup_rounds),
        ("VALIDATION_REVIEW_MAX_REPEATED_TOOL_CALLS", get_validation_review_max_repeated_tool_calls),
    ):
        for bad in ("0", "-1", "abc", "1.5"):
            monkeypatch.setenv(name, bad)
            with pytest.raises(ValueError):
                getter()


def test_new_validation_review_loop_limits_reach_compose_services():
    root = Path(__file__).resolve().parents[5]
    composes = [
        path
        for path in (root / name for name in ("docker-compose.yml", "docker-compose.production.yml"))
        if path.is_file()
    ]
    if not composes:
        pytest.skip("Compose files are not mounted in this test image")
    for path in composes:
        text = path.read_text(encoding="utf-8")
        expected_count = text.count("VALIDATION_REVIEW_PACKET_BYTES")
        assert expected_count > 0
        for key in (
            "VALIDATION_REVIEW_FOLLOWUP_MAX_TURNS",
            "VALIDATION_REVIEW_MAX_FOLLOWUP_ROUNDS",
            "VALIDATION_REVIEW_MAX_REPEATED_TOOL_CALLS",
        ):
            assert text.count(key) == expected_count, (path.name, key)


def test_review_protocol_enforces_over_retirement_and_mass_deferral_guardrails():
    protocol = " ".join(REVIEW_PROTOCOL.split())
    assert "Do not defer unresolved records en masse for targeted follow-up" in protocol
    assert (
        "When targeted follow-up ran on a record or its supporting record and did not "
        "recommend retirement (propose_retirement), do not retire that record via "
        "record_validation_review"
    ) in protocol
    assert "no-new-information follow-up is never grounds to retire a record" in protocol
    assert "decline it if the original evidence establishes in-scope use" in protocol


def test_observations_repeated_tool_call_guard_stops_no_progress_loops():
    seen = Observations(max_repeated_tool_calls=3)
    seen.record_tool("read_review_packet", {"packet_id": None, "page": None}, {"packet_id": "p1", "records": []})
    seen.record_tool("read_review_packet", {"packet_id": None, "page": None}, {"packet_id": "p2", "records": []})
    with pytest.raises(admission.ReviewStopped) as stopped:
        seen.record_tool("read_review_packet", {"packet_id": None, "page": None}, {"packet_id": "p3", "records": []})
    assert stopped.value.reason == "repeated_tool_call_limit"
    assert stopped.value.resource == "read_review_packet"


def test_observations_repeated_conflict_ignores_operation_id_and_resets_on_progress():
    seen = Observations(max_repeated_tool_calls=3)
    conflict = {"state": "conflict", "code": "HistoryConflict", "message": "blocked"}
    seen.record_tool("record_validation_review", {"operation_id": "op-1", "packet_id": "p1"}, conflict)
    seen.record_tool("record_validation_review", {"operation_id": "op-2", "packet_id": "p1"}, conflict)
    # Different pagination read resets the streak.
    seen.record_tool("read_validation_history", {"fact_id": "f1", "sha256": "s1", "offset": 0}, {"content": "a"})
    seen.record_tool("read_validation_history", {"fact_id": "f1", "sha256": "s1", "offset": 100}, {"content": "b"})
    # Successful mutating call resets the streak.
    seen.record_tool("record_validation_review", {"operation_id": "op-3", "packet_id": "p1"}, {"ready": False, "applied": []})
    seen.record_tool("record_validation_review", {"operation_id": "op-4", "packet_id": "p1"}, conflict)
    seen.record_tool("record_validation_review", {"operation_id": "op-5", "packet_id": "p1"}, conflict)
    with pytest.raises(admission.ReviewStopped) as stopped:
        seen.record_tool("record_validation_review", {"operation_id": "op-6", "packet_id": "p1"}, conflict)
    assert stopped.value.reason == "repeated_tool_call_limit"
    assert stopped.value.resource == "record_validation_review"


@pytest.mark.asyncio
async def test_reviewer_run_handles_repeated_tool_call_limit_gracefully(monkeypatch):
    context = ReviewContext(
        HistoryScope("owner", "00000000-0000-0000-0000-000000000001", "session"),
        "episode",
        "supervisor",
    )
    surface = SimpleNamespace(source_tools=[SimpleNamespace(name="read_review_packet")], run_history=object())
    agent = SimpleNamespace(tools=surface.source_tools, tool_surface=surface)
    monkeypatch.setenv("VALIDATION_REVIEW_MAX_REPEATED_TOOL_CALLS", "2")
    monkeypatch.setattr(reviewer, "_require_review_tools", Mock())
    monkeypatch.setattr("src.lib.openai_agents.tool_surface.apply_tool_surface", Mock())
    monkeypatch.setattr("src.lib.prompts.context.commit_pending_prompts", Mock())
    monkeypatch.setattr(reviewer, "flush_phase_config", Mock())
    monkeypatch.setattr("src.lib.observability.cost_context.get_agent_cost_identity", lambda a: {"agent_id": "supervisor"})
    monkeypatch.setattr("src.lib.validation_history.store.SessionLocal", MagicMock())
    monkeypatch.setattr(reviewer.admission, "remaining_reviewer_turns", Mock(return_value=None))
    monkeypatch.setattr("src.lib.validation_review.provider.remaining_seconds", Mock(return_value=None))
    monkeypatch.setattr(
        continuation,
        "inspect",
        Mock(return_value={
            "signature": "sig-1",
            "review": {"ready": False, "state": "pending"},
            "eligible": {"target-1"},
            "causes": [],
            "pending": [],
            "manifest_sha256": "m1",
        }),
    )
    monkeypatch.setattr(
        reviewer.admission,
        "status",
        Mock(return_value={"episode_id": "episode", "state": "pending", "ready": False, "uncovered": []}),
    )

    async def looping_runner(*args, **kwargs):
        record_tool("read_review_packet", {"packet_id": None, "page": None}, {"packet_id": "p1", "records": []})
        record_tool("read_review_packet", {"packet_id": None, "page": None}, {"packet_id": "p2", "records": []})
        return SimpleNamespace(final_output="never reached", to_input_list=lambda: [])

    monkeypatch.setattr("src.lib.openai_agents.runner.run_agent_with_owned_openai_resources", looping_runner)

    result = await reviewer.run(context, agent, input="review")
    assert result["state"] == "needs_curator_review"
    assert result["reason"] == "repeated_tool_call_limit"
    assert result["resource"] == "read_review_packet"
    assert result["review"]["ready"] is False


@pytest.mark.asyncio
async def test_extraction_execution_caps_followup_turns_and_handles_max_turns_gracefully(monkeypatch):
    from agents import MaxTurnsExceeded
    from src.lib.validation_review import extraction_execution, extractor_phase, work

    scope = HistoryScope("owner", "00000000-0000-0000-0000-000000000001", "session")
    monkeypatch.setenv("VALIDATION_REVIEW_FOLLOWUP_MAX_TURNS", "6")
    monkeypatch.setattr(work, "recover", Mock())
    monkeypatch.setattr(
        work,
        "claim",
        Mock(return_value={
            "lease_token": "lease-1",
            "payload": {
                "receipt": {"contract": {"max_turns": 30}},
                "specialist_input": {"history": {"records": []}},
            },
        }),
    )
    monkeypatch.setattr(work, "submit_owned", AsyncMock())
    finished = []
    monkeypatch.setattr(work, "finish", lambda *args, **kwargs: finished.append((args, kwargs)))
    uncertain = Mock()
    monkeypatch.setattr(work, "mark_uncertain", uncertain)

    class _FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, model, key):
            if key == "work-1":
                return SimpleNamespace(kind="extraction_followup", episode_id="ep-1")
            return SimpleNamespace(id="ep-1", artifact_id="art-1", policy={"packet_bytes": 4096, "lease_seconds": 60})

    monkeypatch.setattr("src.lib.validation_history.store.SessionLocal", lambda: _FakeSession())
    monkeypatch.setattr("src.lib.validation_history.store._artifact", Mock())
    monkeypatch.setattr(extractor_phase, "require_matching_contract", Mock())
    seen_max_turns = []

    async def fake_invoke(*args, **kwargs):
        seen_max_turns.append(kwargs["max_turns"])
        raise MaxTurnsExceeded("limit hit")

    monkeypatch.setattr(extractor_phase, "invoke", fake_invoke)

    async def fake_while_owned(coro, *args, **kwargs):
        return await coro

    monkeypatch.setattr(extraction_execution, "_while_owned", fake_while_owned)
    monkeypatch.setattr(extraction_execution, "guarded_await", fake_while_owned)
    monkeypatch.setattr("src.lib.openai_agents.model_request_measurement.install_model_request_measurement", Mock())

    result = await extraction_execution.execute(scope, "work-1", resolve_agent=lambda receipt: object())
    assert seen_max_turns == [6]
    assert result["state"] == "not_applied"
    assert result["code"] == "followup_turns_exhausted"
    assert result["contributions"] == []
    assert len(finished) == 1
    uncertain.assert_not_called()


def test_flow_outcome_classifies_new_exhaustion_reasons():
    for reason in ("followup_rounds_exhausted", "followup_turns_exhausted", "repeated_tool_call_limit"):
        assert flow_outcome.status_for_reason(reason) == "review_exhausted"


def test_flow_step_instruction_prefix_clarifies_capability_boundaries():
    prefix = _build_flow_step_instruction_prefix(
        custom_instructions="Focus on Methods.",
        include_evidence=None,
    )
    assert prefix.startswith("## CUSTOM INSTRUCTIONS")
    assert "HIGHEST PRIORITY" in prefix
    assert "cannot grant external database lookup tools" in prefix
    assert "override locked downstream validator rules" in prefix
    assert "Focus on Methods." in prefix


def test_extract_evidence_records_merges_top_and_extraction_metadata_lists():
    payload = {
        "metadata": {
            "evidence_records": [
                {
                    "evidence_record_id": "ev-new",
                    "entity": "Line-A",
                    "verified_quote": "Added quote",
                    "page": 3,
                    "section": "Methods",
                    "chunk_id": "chunk-new",
                },
            ],
            "extraction_metadata": {
                "evidence_records": [
                    {
                        "evidence_record_id": "ev-orig",
                        "entity": "Line-A",
                        "verified_quote": "Original quote",
                        "page": 2,
                        "section": "Results",
                        "chunk_id": "chunk-orig",
                    },
                    {
                        "evidence_record_id": "ev-new",
                        "entity": "Line-A",
                        "verified_quote": "Added quote",
                        "page": 3,
                        "section": "Methods",
                        "chunk_id": "chunk-new",
                    },
                ],
            },
        },
    }
    records = extract_evidence_records_from_structured_result(payload, payload_evidence="persisted")
    assert [record["evidence_record_id"] for record in records] == ["ev-orig", "ev-new"]

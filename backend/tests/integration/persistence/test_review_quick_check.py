"""Real DB persistence coverage for shadow and strict_skip quick checks and optional clean-accept reasons."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx2
import pytest
from agents import Agent
from openai import AsyncOpenAI
from sqlalchemy import func, select

from src.lib.domain_packs.validator_dispatch import ValidatorRuntimeContext
from src.lib.flows.output_projection import (
    FlowOutputProjectionPlan,
    apply_projection_plan,
    build_flow_output_artifact_bundle,
)
from src.lib.observability.cost_context import attach_agent_cost_identity
from src.lib.validation_history import runtime, store
from src.lib.validation_review import admission, chat, decisions, flow_steps, quick_check, reads
from src.lib.validation_review.decisions_transport import OpenAIDecisionsTransport
from src.lib.validation_review.chat import ChatReview
from src.lib.validation_review.decisions import ReviewContext
from src.lib.validation_review.flow import FlowReview
from src.models.sql.validation_history import ValidationFact
from src.models.sql.validation_review import ValidationReviewEpisode
from src.schemas.domain_envelope import CuratableObjectEnvelope, DomainEnvelope
from tests.cancellation_test_support import install_cancel_reader
from tests.integration.persistence.chat_turn_support import record_user_turn
from tests.integration.persistence.test_chat_review_adapter import (
    checkpoint_provider,
    migrated as migrated,
    planned as planned,
    scope as scope,
)
from tests.integration.persistence.test_review_grouped_sources import (
    QUOTE,
    _build,
    _evidence,
    _object,
    _targets,
)
from tests.unit.lib.domain_packs.test_validator_dispatch import _result_payload


@pytest.fixture(autouse=True)
def cancel_reader(monkeypatch):
    install_cancel_reader(monkeypatch, AsyncMock(return_value=False))


def _fact_count(artifact):
    with store.SessionLocal() as db:
        return db.scalar(select(func.count()).select_from(ValidationFact).where(ValidationFact.artifact_id == artifact))


def test_quick_check_reads_the_pinned_packet_without_writing_history(scope):
    objects = [_object(index, ["e1", "e2"] if index % 2 else ["e1"]) for index in range(3)]
    envelope, artifact, episode, _, _ = _build(scope, objects, [_evidence("e1"), _evidence("e2", QUOTE + " second")])
    page = reads.review_packet(scope, episode)
    before = _fact_count(artifact)

    body = quick_check._load_packet(scope, episode, page["packet_id"])

    assert _fact_count(artifact) == before, "reading for the shadow check pins or appends nothing"
    assert body["records"] == page["records"] and body["evidence"] == page["evidence"]
    records = quick_check.packet_records(body)
    assert [(record["record"], record["target_id"], record["kind"]) for record in records] == [
        (f"R{index + 1}", target, "object") for index, target in enumerate(_targets(envelope))
    ]
    text = quick_check.build_input(
        "List the reagents.", quick_check.ordered(quick_check.rendered_records(records), "forward")
    )
    assert text.count(f'evidence E1 (page 1, Appendix 1): "{QUOTE}"') == 3
    assert text.count(f'evidence E2 (page 1, Appendix 1): "{QUOTE} second"') == 1
    assert '  label: "VT0"' in text and "class_key" not in text


def test_quick_check_cannot_read_a_packet_outside_its_review(scope):
    _, _, episode, _, _ = _build(scope, [_object(0, ["e1"])], [_evidence("e1")])
    page = reads.review_packet(scope, episode)
    other = store.HistoryScope(scope.owner_id, scope.document_id, "another-session")
    with pytest.raises(store.HistoryAccessError):
        quick_check._load_packet(other, episode, page["packet_id"])
    with pytest.raises(store.HistoryConflict):
        quick_check._load_packet(scope, episode, "not-a-packet")


def _luna_answers(questions, overrides=None):
    overrides = overrides or {}
    answers = []
    for question in questions:
        name = question["name"]
        if question["type"] == "choice":
            accept = overrides.get(name, 0.92)
            answers.append(
                {
                    "type": "choice",
                    "name": name,
                    "choice": "accept",
                    "confidence": accept,
                    "probabilities": [
                        {"value": "accept", "probability": accept},
                        {"value": "remove_out_of_scope", "probability": 0.0},
                        {"value": "needs_review", "probability": round(1 - accept, 6)},
                    ],
                }
            )
            continue
        negated = name.startswith(("sup_neg", "own_neg"))
        probability = overrides.get(name, 0.02 if negated else 0.98)
        answers.append({"type": "predicate", "name": name, "probability": probability})
    return answers


def _install_fake_luna(monkeypatch, respond=None):
    requests = []

    def default_respond(body):
        return {
            "answers": _luna_answers(body["questions"]),
            "usage": {"input_tokens": 1200, "output_tokens": 0},
        }

    responder = respond or default_respond

    async def handler(request):
        body = json.loads(request.content)
        requests.append(body)
        result = responder(body)
        if isinstance(result, httpx2.Response):
            return result
        return httpx2.Response(200, json=result)

    monkeypatch.setattr(
        quick_check,
        "_decisions_client",
        lambda provider=None: OpenAIDecisionsTransport(
            AsyncOpenAI(
                api_key="test-key",
                base_url="https://decisions.example.test/v1",
                max_retries=0,
                http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
            )
        ),
    )
    return requests


def _install_validator_answers(monkeypatch):
    def run(request, binding, **kwargs):
        return {
            **_result_payload(request, resolved_values={"curie": "ECO:0000314"}),
            "resolved_objects": [],
        }

    monkeypatch.setattr(
        "src.lib.validation_review.validator_adapter._default_package_scoped_validator_runner",
        lambda: run,
    )
    monkeypatch.setattr(
        "src.lib.validation_review.validator_adapter._default_package_scoped_validator_batch_runner",
        lambda: lambda *args, **kwargs: pytest.fail("Unexpected batch runner"),
    )


def _capture_trace_and_sentry(monkeypatch):
    events = []
    reports = []
    monkeypatch.setattr(
        "src.lib.openai_agents.extraction_trace_events.write_extraction_trace_event",
        lambda **kw: events.append(kw),
    )
    monkeypatch.setattr(
        "src.lib.observability.runtime.report_runtime_exception",
        lambda exc, **kw: reports.append((exc, kw)) or True,
    )
    return events, reports


def _project_review_reasons(owner_id, document_id, pack, envelope, monkeypatch):
    monkeypatch.setattr("src.lib.flows.export_fields.packaged_domain_pack", lambda *a, **kw: pack)
    bundle = build_flow_output_artifact_bundle(
        user_id=owner_id,
        document_id=document_id,
        completed_steps=[
            {
                "step": 1,
                "node_id": "extract",
                "agent_id": "fixture",
                "agent_name": "Fixture",
                "candidate": SimpleNamespace(
                    payload_json=envelope.model_dump(mode="json"),
                    agent_key="fixture",
                    adapter_key="fixture",
                    candidate_count=len(envelope.extracted_objects),
                    conversation_summary="done",
                ),
            }
        ],
        flow_name="Quick check projection",
        output_format="json",
    )
    plan = FlowOutputProjectionPlan.model_validate(
        {
            "format": "json",
            "row_source": "object",
            "missing_value": None,
            "columns": [
                {"key": "pending_ref", "field_ref": "object.pending_ref_id"},
                {"key": "review_reason", "field_ref": "object.review_reason"},
            ],
        }
    )
    bundle_rows = bundle.rows_for_source("object")
    return apply_projection_plan(bundle, plan).rows, bundle_rows


def _supervisor_agent():
    supervisor = Agent(name="Test Supervisor", model="gpt-test", instructions="Review records.")
    attach_agent_cost_identity(supervisor, {"agent_id": "supervisor", "agent_role": "supervisor"})
    return supervisor


def _three_record_envelope(pack_id, scope_obj):
    envelope = DomainEnvelope(
        envelope_id=uuid4().hex,
        domain_pack_id=pack_id,
        extracted_objects=[
            CuratableObjectEnvelope(
                object_type="Annotation",
                pending_ref_id=label,
                payload={"evidence_code_curies": [f"eco:{label}"]},
            )
            for label in ("A", "B", "C")
        ],
    )
    return runtime.capture_extraction(
        scope=scope_obj,
        producer_id=uuid4().hex,
        typed=envelope.model_dump(mode="json"),
        envelope=envelope,
        provenance={},
    )


@pytest.mark.asyncio
async def test_chat_strict_skip_full_skip_completes_with_zero_reviewer_turns_and_none_reason(
    planned, monkeypatch
):
    item = planned
    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_MODE", "strict_skip")
    _install_validator_answers(monkeypatch)
    requests = _install_fake_luna(monkeypatch)
    events, reports = _capture_trace_and_sentry(monkeypatch)

    create_phase = Mock(side_effect=AssertionError("sol phase must not be created on full skip"))
    run_reviewer = AsyncMock(side_effect=AssertionError("sol must not run on full skip"))
    monkeypatch.setattr(chat.reviewer, "create_supervisor_phase", create_phase)
    monkeypatch.setattr(chat.reviewer, "run", run_reviewer)

    turn_id, question = uuid4().hex, "Extract the three annotations from this paper."
    record_user_turn(
        owner_id=item.scope.owner_id,
        session_id=item.scope.session_id,
        turn_id=turn_id,
        question=question,
    )
    chat_review = ChatReview(
        item.scope.owner_id,
        item.scope.document_id,
        item.scope.session_id,
        turn_id,
        _supervisor_agent(),
        (),
        question,
    )
    envelope = _three_record_envelope(item.pack.pack_id, item.scope)
    await chat_review.receive(
        envelope,
        item.pack,
        agent_key="fixture",
        adapter_key="fixture",
        tool_name="ask_fixture",
        execution_receipt=None,
        context=ValidatorRuntimeContext(
            user_id=item.scope.owner_id,
            document_id=item.scope.document_id,
            authenticated_groups=(),
        ),
    )

    outcomes = await chat_review.resume()

    assert len(outcomes) == 1
    assert outcomes[0]["output"] is None
    assert outcomes[0]["review"]["ready"] is True
    assert outcomes[0]["review"]["state"] == "complete"
    assert len(requests) == 2
    create_phase.assert_not_called()
    run_reviewer.assert_not_awaited()
    assert reports == []

    [record] = chat_review.records()
    ref = chat_review.reference(record)
    with store.SessionLocal() as db:
        ep = db.get(ValidationReviewEpisode, ref["episode_id"])
        assert ep is not None and ep.state == "complete"
        summary_fact = db.scalar(
            select(ValidationFact).where(
                ValidationFact.artifact_id == ref["artifact_id"],
                ValidationFact.parent_id == ref["episode_id"],
                ValidationFact.kind == "review_supervisor_summary",
            )
        )
        assert summary_fact is not None
        decision_fact = db.scalar(
            select(ValidationFact).where(
                ValidationFact.artifact_id == ref["artifact_id"],
                ValidationFact.kind == "decision",
            )
        )
        assert decision_fact is not None
        decision_body = store._content(db, decision_fact)
        assert decision_body["actor"] == {
            "type": "agent",
            "id": "validation_review.quick_check:gpt-6-luna",
        }

    # Episode is complete/ready, so pin_review_packet returns None without hitting Luna.
    assert reads.pin_review_packet(chat_review.history_scope(record), ref["episode_id"]) is None

    strict_events = [e for e in events if e["event_type"] == "review_quick_check.strict_skip"]
    assert len(strict_events) == 1
    assert strict_events[0]["output_summary"]["skipped_reviewer"] is True
    assert strict_events[0]["output_summary"]["auto_accepted_record_count"] == 3
    assert strict_events[0]["output_summary"]["auto_accepted_handle_count"] == 3

    published = chat_review.checkpoint(record).envelope
    rows, bundle_rows = _project_review_reasons(
        item.scope.owner_id, item.scope.document_id, item.pack, published, monkeypatch
    )
    assert len(rows) == 3
    assert all(row["review_reason"] is None for row in rows)
    assert all(row["object.review_reason"] is None for row in bundle_rows)


@pytest.mark.asyncio
async def test_flow_strict_skip_full_skip_completes_end_to_end_with_zero_reviewer_turns(
    planned, monkeypatch
):
    item = planned
    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_MODE", "strict_skip")
    _install_validator_answers(monkeypatch)
    requests = _install_fake_luna(monkeypatch)
    events, reports = _capture_trace_and_sentry(monkeypatch)

    monkeypatch.setattr(
        chat.reviewer,
        "create_supervisor_phase",
        Mock(side_effect=AssertionError("sol phase must not be created on flow full skip")),
    )
    monkeypatch.setattr(
        chat.reviewer,
        "run",
        AsyncMock(side_effect=AssertionError("sol must not run on flow full skip")),
    )

    run_id = uuid4().hex
    step = flow_steps.claim(item.scope, run_id=run_id, node_id="extract", contract={"extractor": "saved"})
    parent_scope = admission.create_scope(
        item.scope,
        operation_id="batch:" + run_id,
        kind="discovered_batch",
        targets=0,
        episodes=0,
    )
    flow = FlowReview(
        owner_id=item.scope.owner_id,
        document_id=item.scope.document_id,
        session_id=item.scope.session_id,
        turn_id=run_id,
        supervisor=_supervisor_agent(),
        authenticated_groups=(),
        user_request="Extract the three annotations.",
        flow_run_id=run_id,
        step_id=step["step_id"],
        node_id="extract",
        validation_groups=[
            {"state": "automatic", "binding_id": match.binding.binding_id}
            for match in item.plan.matches[:1]
        ],
        parent_scope_id=parent_scope,
        configured_nodes={},
        step_provenance={
            "flow_id": "fixture",
            "flow_name": "Fixture flow",
            "step": 1,
            "agent_name": "Fixture extractor",
            "tool_name": "extract",
        },
        execution_context={
            "captured_at": datetime.now(timezone.utc).isoformat(),
            "source_kind": "flow",
            "flow_id": "fixture",
            "step_id": "extract",
            "agent_key": "fixture",
            "executed_query": "Extract the three annotations.",
            "document": None,
        },
    )
    source_scope = store.HistoryScope(item.scope.owner_id, item.scope.document_id, uuid4().hex)
    envelope = _three_record_envelope(item.pack.pack_id, source_scope)
    await flow.receive(
        envelope,
        item.pack,
        agent_key="fixture",
        adapter_key="fixture",
        tool_name="extract",
        execution_receipt=None,
        context=ValidatorRuntimeContext(
            user_id=item.scope.owner_id,
            document_id=item.scope.document_id,
            authenticated_groups=(),
        ),
    )

    final_envelope = await flow.finish_review()

    assert len(requests) == 2
    assert reports == []
    assert len(final_envelope.extracted_objects) == 3
    ref = flow.reference(flow.record)
    with store.SessionLocal() as db:
        ep = db.get(ValidationReviewEpisode, ref["episode_id"])
        assert ep is not None and ep.state == "complete"
        summary_fact = db.scalar(
            select(ValidationFact).where(
                ValidationFact.artifact_id == ref["artifact_id"],
                ValidationFact.parent_id == ref["episode_id"],
                ValidationFact.kind == "review_supervisor_summary",
            )
        )
        assert summary_fact is not None

    strict_events = [e for e in events if e["event_type"] == "review_quick_check.strict_skip"]
    assert len(strict_events) == 1
    assert strict_events[0]["output_summary"]["skipped_reviewer"] is True

    rows, bundle_rows = _project_review_reasons(
        item.scope.owner_id, item.scope.document_id, item.pack, final_envelope, monkeypatch
    )
    assert all(row["review_reason"] is None for row in rows)
    assert all(row["object.review_reason"] is None for row in bundle_rows)


@pytest.mark.asyncio
async def test_chat_strict_skip_partial_skip_never_auto_removes_and_hands_remaining_records_to_sol(
    planned, monkeypatch
):
    item = planned
    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_MODE", "strict_skip")
    monkeypatch.setattr("src.lib.prompts.assembly.get_all_active_prompts", lambda: {})
    _install_validator_answers(monkeypatch)
    events, reports = _capture_trace_and_sentry(monkeypatch)

    # R1 (A) -> skip, R2 (B) -> remove (must NOT auto-remove), R3 (C) -> sol.
    def partial_respond(body):
        is_forward = body["prompt_cache_key"].endswith(":forward")
        r2 = "R2" if is_forward else "R2"
        r3 = "R3" if is_forward else "R1"
        overrides = {
            f"scope_lenient__{r2}": 0.05,
            f"choice3__{r2}": 0.05,
            f"scope_lenient__{r3}": 0.65,
            f"choice3__{r3}": 0.4,
        }
        return {
            "answers": _luna_answers(body["questions"], overrides=overrides),
            "usage": {"input_tokens": 900, "output_tokens": 0},
        }

    _install_fake_luna(monkeypatch, respond=partial_respond)

    seen_packets = []

    async def fake_reviewer_run(context, agent, **kwargs):
        packet = reads.review_packet(context.history_scope, context.episode_id)
        seen_packets.append(packet)
        # Only B and C remain undecided; A was already auto-accepted by strict_skip.
        handles = [entry["handle"] for rec in packet["records"] for entry in rec["review"]]
        decisions.record_packet_decisions(
            context,
            checkpoint_request=chat_review.checkpoint(chat_review.records()[0]),
            operation_id="sol-remaining",
            packet_id=packet["packet_id"],
            packet_decisions=[
                {"handle": handles[0], "action": "accept", "reason": None},
                {"handle": handles[1], "action": "accept", "reason": "Supported with minor assay caveat."},
            ],
        )
        return {"output": "Reviewed remaining records.", "review": admission.status(context.history_scope, context.episode_id)}

    monkeypatch.setattr(chat.reviewer, "run", fake_reviewer_run)

    turn_id, question = uuid4().hex, "Extract annotations for this paper."
    record_user_turn(
        owner_id=item.scope.owner_id,
        session_id=item.scope.session_id,
        turn_id=turn_id,
        question=question,
    )
    chat_review = ChatReview(
        item.scope.owner_id,
        item.scope.document_id,
        item.scope.session_id,
        turn_id,
        _supervisor_agent(),
        (),
        question,
    )
    envelope = _three_record_envelope(item.pack.pack_id, item.scope)
    await chat_review.receive(
        envelope,
        item.pack,
        agent_key="fixture",
        adapter_key="fixture",
        tool_name="ask_fixture",
        execution_receipt=None,
        context=ValidatorRuntimeContext(
            user_id=item.scope.owner_id,
            document_id=item.scope.document_id,
            authenticated_groups=(),
        ),
    )

    outcomes = await chat_review.resume()

    assert len(outcomes) == 1 and outcomes[0]["review"]["ready"] is True
    assert reports == []
    assert len(seen_packets) == 1
    remaining_codes = [rec["values"]["evidence_code_curies"][0] for rec in seen_packets[0]["records"]]
    assert remaining_codes == ["eco:B", "eco:C"]

    strict_events = [e for e in events if e["event_type"] == "review_quick_check.strict_skip"]
    assert len(strict_events) == 1
    payload = strict_events[0]["output_summary"]
    assert payload["skipped_reviewer"] is False
    assert payload["auto_accepted_record_count"] == 1
    rows_by_rec = {row["record"]: row for row in payload["records"]}
    assert rows_by_rec["R1"]["applied_route"] == "skip"
    assert rows_by_rec["R2"]["routes"]["strict"] == "remove" and rows_by_rec["R2"]["applied_route"] == "sol"
    assert rows_by_rec["R3"]["routes"]["strict"] == "sol" and rows_by_rec["R3"]["applied_route"] == "sol"

    [record] = chat_review.records()
    published = chat_review.checkpoint(record).envelope
    rows, bundle_rows = _project_review_reasons(
        item.scope.owner_id, item.scope.document_id, item.pack, published, monkeypatch
    )
    projected = {row["pending_ref"]: row["review_reason"] for row in rows}
    bundle_reasons = {row["object.pending_ref_id"]: row["object.review_reason"] for row in bundle_rows}
    assert projected["A"] is None and bundle_reasons["A"] is None
    assert projected["B"] is None and bundle_reasons["B"] is None
    assert projected["C"] == "evidence_code_curies[0]: Supported with minor assay caveat."
    assert bundle_reasons["C"] == "evidence_code_curies[0]: Supported with minor assay caveat."


@pytest.mark.asyncio
async def test_chat_strict_skip_fails_open_to_sol_with_full_packet(planned, monkeypatch):
    item = planned
    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_MODE", "strict_skip")
    monkeypatch.setattr("src.lib.prompts.assembly.get_all_active_prompts", lambda: {})
    _install_validator_answers(monkeypatch)
    events, reports = _capture_trace_and_sentry(monkeypatch)
    _install_fake_luna(
        monkeypatch,
        respond=lambda body: httpx2.Response(503, json={"error": {"message": "service unavailable"}}),
    )

    seen_packets = []

    async def fake_reviewer_run(context, agent, **kwargs):
        packet = reads.review_packet(context.history_scope, context.episode_id)
        seen_packets.append(packet)
        handles = [entry["handle"] for rec in packet["records"] for entry in rec["review"]]
        decisions.record_packet_decisions(
            context,
            checkpoint_request=chat_review.checkpoint(chat_review.records()[0]),
            operation_id="sol-after-fail-open",
            packet_id=packet["packet_id"],
            packet_decisions=[{"handle": handle, "action": "accept", "reason": None} for handle in handles],
        )
        return {"output": None, "review": admission.status(context.history_scope, context.episode_id)}

    monkeypatch.setattr(chat.reviewer, "run", fake_reviewer_run)

    turn_id, question = uuid4().hex, "Extract annotations."
    record_user_turn(
        owner_id=item.scope.owner_id,
        session_id=item.scope.session_id,
        turn_id=turn_id,
        question=question,
    )
    chat_review = ChatReview(
        item.scope.owner_id,
        item.scope.document_id,
        item.scope.session_id,
        turn_id,
        _supervisor_agent(),
        (),
        question,
    )
    envelope = _three_record_envelope(item.pack.pack_id, item.scope)
    await chat_review.receive(
        envelope,
        item.pack,
        agent_key="fixture",
        adapter_key="fixture",
        tool_name="ask_fixture",
        execution_receipt=None,
        context=ValidatorRuntimeContext(
            user_id=item.scope.owner_id,
            document_id=item.scope.document_id,
            authenticated_groups=(),
        ),
    )

    outcomes = await chat_review.resume()

    assert len(outcomes) == 1 and outcomes[0]["review"]["ready"] is True
    assert len(reports) == 1
    assert len(seen_packets) == 1
    assert len(seen_packets[0]["records"]) == 3
    strict_events = [e for e in events if e["event_type"] == "review_quick_check.strict_skip"]
    assert len(strict_events) == 1
    assert strict_events[0]["output_summary"]["status"] == "failed"
    assert strict_events[0]["output_summary"]["skipped_reviewer"] is False


@pytest.mark.asyncio
async def test_pin_review_packet_skips_curator_requested_workspace_rounds(planned, monkeypatch):
    from src.lib.validation_history import selections

    item = planned
    _install_validator_answers(monkeypatch)
    await item.adapter.initial()

    # Normal episode pins cleanly.
    pinned = reads.pin_review_packet(item.scope, item.ep)
    assert pinned is not None
    packet_id, body = pinned
    assert packet_id and body["handles"]

    # Create a curator-requested scoped round (review_target_ids is not None) on the same artifact.
    with store.SessionLocal() as db:
        ep_body = selections.effective_episode(db, store._fact(db, item.aid, item.ep, kind="review_episode"))
        first_unit = ep_body["obligations"][0]["target_id"]
    scoped_ep = selections.start_episode(
        item.scope,
        item.aid,
        episode={
            "episode_id": str(uuid4()),
            "obligations": ep_body["obligations"],
            "reason": "Curator requested re-review.",
            "review_target_ids": [first_unit],
            "retained_episode_ids": {},
        },
    )
    ws_scope = admission.create_scope(
        item.scope, operation_id="ws:" + uuid4().hex, kind="workspace_operation", targets=10, episodes=2
    )
    doc_scope = admission.create_scope(
        item.scope,
        operation_id="ws-doc:" + uuid4().hex,
        kind="document_run",
        targets=10,
        episodes=2,
        parent_id=ws_scope,
    )
    admission.attach_episode(
        item.scope,
        artifact_id=item.aid,
        episode_id=scoped_ep,
        scope_id=doc_scope,
        predecessor_id=item.ep,
        renewal_actor_id=item.scope.owner_id,
        renewal_reason="Curator requested re-review.",
        curator_round=True,
    )
    assert reads.pin_review_packet(item.scope, scoped_ep) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("planned", ["optional-absence"], indirect=True)
async def test_non_trivial_actions_and_applicability_accept_still_require_non_empty_reason(
    planned, monkeypatch
):
    item = planned
    page = reads.review_packet(item.scope, item.ep)
    handle = page["records"][0]["review"][0]["handle"]
    ctx = ReviewContext(item.scope, item.ep, "supervisor.validation_review")

    for empty_reason in (None, "", "   "):
        with pytest.raises(ValueError, match="Review reason must be nonempty"):
            decisions.record_packet_decisions(
                ctx,
                checkpoint_request=checkpoint_provider(item)(),
                operation_id="empty-applicability-" + uuid4().hex,
                packet_id=page["packet_id"],
                packet_decisions=[
                    {
                        "handle": handle,
                        "action": "accept",
                        "reason": empty_reason,
                        "absence_assessment": "omission_supported",
                    }
                ],
            )
        for action in ("defer", "reject", "revoke"):
            with pytest.raises(ValueError, match="Review reason must be nonempty"):
                decisions.record_packet_decisions(
                    ctx,
                    checkpoint_request=checkpoint_provider(item)(),
                    operation_id=f"empty-{action}-" + uuid4().hex,
                    packet_id=page["packet_id"],
                    packet_decisions=[{"handle": handle, "action": action, "reason": empty_reason}],
                )


@pytest.mark.asyncio
async def test_earlier_clean_accept_with_empty_reason_never_emits_dangling_prefix_when_set_aside(
    planned, monkeypatch
):
    from src.lib.flows import output_projection
    from src.lib.validation_history import projection, selections

    item = planned
    _install_validator_answers(monkeypatch)
    await item.adapter.initial()
    packet = reads.review_packet(item.scope, item.ep)
    first_handle, second_handle = [entry["handle"] for entry in packet["records"][0]["review"]]
    ctx = ReviewContext(item.scope, item.ep, "supervisor.validation_review")
    checkpoint = checkpoint_provider(item)

    # Clean accept first field with empty reason and defer second so the episode stays open.
    decisions.record_packet_decisions(
        ctx,
        checkpoint_request=checkpoint(),
        operation_id="clean-accept-first",
        packet_id=packet["packet_id"],
        packet_decisions=[
            {"handle": first_handle, "action": "accept", "reason": None},
            {"handle": second_handle, "action": "defer", "reason": "Checking second code."},
        ],
    )
    envelope = checkpoint().envelope
    with store.SessionLocal() as db:
        manifest = selections.manifest_in_transaction(db, item.scope, item.aid, episode_id=item.ep)
        records_map = {
            obj.metadata["validation_history"]["target_id"]: obj.metadata["validation_history"]
            for obj in envelope.extracted_objects
        }
        assert projection.standing_decision_reasons_in_transaction(db, item.aid, manifest, records_map) == {}
        first_unit = manifest["units"][0]["target_id"]
        record_target_id = next(iter(records_map))
        attempt_id = manifest["units"][0]["attempt_id"]

    # Now defer the previously clean-accepted unit (it keeps its standing accepted value
    # with empty reason AND gets a current defer reason).
    decisions.record_decisions(
        ctx,
        checkpoint_request=checkpoint(),
        operation_id="defer-after-clean-accept",
        entries=[
            {
                "target_id": first_unit,
                "decision_unit_id": first_unit,
                "expected_version": 1,
                "action": "defer",
                "reason": "Needs curator confirmation.",
                "logical_attempt_id": attempt_id,
            }
        ],
    )
    envelope = checkpoint().envelope
    with store.SessionLocal() as db:
        manifest = selections.manifest_in_transaction(db, item.scope, item.aid, episode_id=item.ep)
        records_map = {
            obj.metadata["validation_history"]["target_id"]: obj.metadata["validation_history"]
            for obj in envelope.extracted_objects
        }
        standing = projection.standing_decision_reasons_in_transaction(
            db, item.aid, manifest, records_map, set_aside_units={first_unit}
        )
        assert standing == {record_target_id: [("evidence_code_curies[0]", None, "Needs curator confirmation.")]}

    # Verify the exported cell carries only the set-aside reason and no "Accepted earlier" prefix.
    obj_item = envelope.extracted_objects[0].model_dump(mode="json")
    obj_row = {"object.pending_ref_id": obj_item.get("pending_ref_id")}
    output_projection._attach_review_fields([obj_row], [obj_item], [], standing, {})
    assert obj_row["object.review_reason"] == "evidence_code_curies[0]: Needs curator confirmation."
    assert "Accepted earlier" not in obj_row["object.review_reason"]


@pytest.mark.asyncio
async def test_strict_skip_does_not_overwrite_prior_deferred_extraction_only_record(scope, monkeypatch):
    from src.lib.validation_history import selections

    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_MODE", "strict_skip")
    requests = _install_fake_luna(monkeypatch)
    events, reports = _capture_trace_and_sentry(monkeypatch)

    _, artifact, episode, _, _ = _build(scope, [_object(0, ["e1"])], [_evidence("e1")])
    ctx = ReviewContext(scope, episode, "supervisor.validation_review")

    # Defer the extraction-only record (leaves review="pending", bumps version to 1).
    with store.SessionLocal.begin() as db:
        manifest = selections.manifest_in_transaction(db, scope, artifact, episode_id=episode)
        unit_id = manifest["units"][0]["target_id"]
        store.apply_decisions_in_transaction(
            db,
            scope,
            artifact,
            operation_id="defer-first:" + uuid4().hex,
            actor={"type": "agent", "id": "supervisor.validation_review"},
            entries=[
                {
                    "target_id": unit_id,
                    "expected_version": 0,
                    "action": "defer",
                    "reason": "Needs targeted follow-up before acceptance.",
                    "subject": "baseline",
                }
            ],
        )

    # Fresh packet omits earlier_decision (because review=="pending"), but expected_version == 1.
    pinned = reads.pin_review_packet(scope, episode)
    assert pinned is not None
    _, pinned_body = pinned
    pinned_entry = pinned_body["records"][0]["review"][0]
    assert "earlier_decision" not in pinned_entry
    assert pinned_body["handles"][pinned_entry["handle"]]["expected_version"] == 1

    record_spy = Mock(side_effect=AssertionError("strict_skip must not overwrite a deferred record"))
    monkeypatch.setattr(decisions, "record_packet_decisions", record_spy)

    outcome = await quick_check.apply_strict_skip(
        ctx,
        curator_request="List the reagents.",
        record=SimpleNamespace(metadata={"execution_context": {"source_kind": "chat"}}),
        checkpoint_provider=Mock(),
        advance_work=AsyncMock(),
    )

    assert outcome is None
    assert len(requests) == 2
    assert reports == []
    record_spy.assert_not_called()
    strict_events = [e for e in events if e["event_type"] == "review_quick_check.strict_skip"]
    assert len(strict_events) == 1
    payload = strict_events[0]["output_summary"]
    assert payload["auto_accepted_record_count"] == 0
    assert payload["skipped_reviewer"] is False
    assert payload["records"][0]["applied_route"] == "sol"
    assert payload["records"][0]["skip_blocked_reason"] == "prior_decision_version"
    # Confirm the deferred state is still intact in the DB.
    with store.SessionLocal() as db:
        state = store._current(db, artifact, unit_id)
        assert state["action"] == "defer" and state["review"] == "pending" and state["version"] == 1


def test_pin_review_packet_checks_live_admission_and_writes_no_unused_packet_facts(scope, monkeypatch):
    from datetime import timedelta

    monkeypatch.setenv("VALIDATION_REVIEW_DEADLINE_SECONDS", "10")
    _, artifact, episode, _, _ = _build(scope, [_object(0, ["e1"])], [_evidence("e1")])
    # On an extraction-only episode with deadline_seconds configured and started_at unset,
    # pinning an active packet starts the episode clock and returns the absolute expiry timestamp.
    pinned = reads.pin_review_packet(scope, episode, with_deadline=True)
    assert pinned is not None
    _, _, deadline_at = pinned
    with store.SessionLocal() as db:
        ep = db.get(ValidationReviewEpisode, episode)
        assert ep is not None and ep.started_at is not None
        assert deadline_at == ep.started_at + timedelta(seconds=10)

    # Expire the episode clock: returns None without persisting any new packet fact.
    real_now = admission.now
    monkeypatch.setattr(admission, "now", lambda: real_now() + timedelta(seconds=60))
    before = _fact_count(artifact)
    assert reads.pin_review_packet(scope, episode, with_deadline=True) is None
    assert _fact_count(artifact) == before

    # Restore clock inside deadline; document retirement also returns None without writing a packet fact.
    from uuid import UUID

    monkeypatch.setattr(admission, "now", real_now)
    with store.SessionLocal.begin() as db:
        store.retire_document_history(db, UUID(scope.document_id))
    before_retire = _fact_count(artifact)
    assert reads.pin_review_packet(scope, episode) is None
    assert _fact_count(artifact) == before_retire


@pytest.mark.asyncio
@pytest.mark.parametrize("planned", ["dependent"], indirect=True)
async def test_strict_skip_blocks_record_with_waiting_dependent_validator_and_falls_through_to_sol(planned, monkeypatch):
    item = planned
    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_MODE", "strict_skip")
    monkeypatch.setattr("src.lib.prompts.assembly.get_all_active_prompts", lambda: {})
    _install_validator_answers(monkeypatch)
    _install_fake_luna(monkeypatch)
    events, reports = _capture_trace_and_sentry(monkeypatch)

    seen_packets = []

    async def fake_reviewer_run(context, agent, **kwargs):
        packet = reads.review_packet(context.history_scope, context.episode_id)
        seen_packets.append(packet)
        return {"output": None, "review": admission.status(context.history_scope, context.episode_id)}

    monkeypatch.setattr(chat.reviewer, "run", fake_reviewer_run)

    turn_id, question = uuid4().hex, "Extract annotation with dependent validation."
    record_user_turn(
        owner_id=item.scope.owner_id,
        session_id=item.scope.session_id,
        turn_id=turn_id,
        question=question,
    )
    chat_review = ChatReview(
        item.scope.owner_id,
        item.scope.document_id,
        item.scope.session_id,
        turn_id,
        _supervisor_agent(),
        (),
        question,
    )
    envelope = DomainEnvelope(
        envelope_id=uuid4().hex,
        domain_pack_id=item.pack.pack_id,
        extracted_objects=[
            CuratableObjectEnvelope(
                object_type="Annotation",
                pending_ref_id="dep-1",
                payload={"evidence_code_curies": ["eco:dep-1"]},
            )
        ],
    )
    envelope = runtime.capture_extraction(
        scope=item.scope,
        producer_id=uuid4().hex,
        typed=envelope.model_dump(mode="json"),
        envelope=envelope,
        provenance={},
    )
    await chat_review.receive(
        envelope,
        item.pack,
        agent_key="fixture",
        adapter_key="fixture",
        tool_name="ask_fixture",
        execution_receipt=None,
        context=ValidatorRuntimeContext(
            user_id=item.scope.owner_id,
            document_id=item.scope.document_id,
            authenticated_groups=(),
        ),
    )

    outcomes = await chat_review.resume()

    assert len(outcomes) == 1
    assert reports == []
    assert len(seen_packets) == 1
    strict_events = [e for e in events if e["event_type"] == "review_quick_check.strict_skip"]
    assert len(strict_events) == 1
    payload = strict_events[0]["output_summary"]
    assert payload["skipped_reviewer"] is False
    assert payload["auto_accepted_record_count"] == 0
    assert payload["records"][0]["applied_route"] == "sol"
    assert payload["records"][0]["skip_blocked_reason"] == "waiting"


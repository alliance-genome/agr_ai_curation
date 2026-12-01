"""The saved flow record a curator opens after a targeted extractor follow-up."""

from datetime import datetime, timezone
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from agents import Agent

from src.lib.curation_workspace.adapter_registry import resolve_curation_domain_pack_by_id
from src.lib.curation_workspace.bootstrap_service import bootstrap_document_session, run_flow_curation_handoff
from src.lib.curation_workspace.domain_envelope_normalization import domain_envelope_from_extraction_result
from src.lib.curation_workspace.session_queries import get_session_workspace
from src.lib.domain_packs.validator_dispatch import ValidatorRuntimeContext
from src.lib.observability.cost_context import attach_agent_cost_identity
from src.lib.validation_history import runtime, selections, store
from src.lib.validation_review import admission, continuation, decisions, extractor_phase, flow_steps
from src.lib.validation_review.flow import FlowReview
from src.lib.validation_review.validator_adapter import ValidatorAdapter
from src.schemas.curation_workspace import CurationDocumentBootstrapRequest, CurationExtractionResultRecord
from tests.cancellation_test_support import install_cancel_reader
from tests.integration.persistence.test_topic_entity_tag_persistence import EVIDENCE, _proposal_payload
from tests.integration.persistence.test_validation_history import migrated as migrated, scope as scope


@pytest.fixture
async def tag_flow(scope, migrated, request, monkeypatch):
    install_cancel_reader(monkeypatch, AsyncMock(return_value=False))
    negated = request.param
    agent_key = "gene_expression_topic_tag"
    adapter_key = "topic_entity_tag"
    payload = _proposal_payload(
        monkeypatch,
        negated=negated,
        rationale="First-pass rationale.",
        evidence_record_ids=[] if negated else ["evidence-1"],
        run_evidence=[] if negated else EVIDENCE,
    )
    now = datetime.now(timezone.utc)
    seed = CurationExtractionResultRecord(
        extraction_result_id=str(uuid4()),
        document_id=scope.document_id,
        agent_key=agent_key,
        adapter_key=adapter_key,
        source_kind="flow",
        candidate_count=1,
        payload_json=payload,
        created_at=now,
    )
    agent = Agent(name="Fixture extractor", instructions="Check the supplied record.", model="test")
    envelope = domain_envelope_from_extraction_result(seed, stored=False)
    envelope = runtime.capture_extraction(
        scope=scope,
        producer_id=uuid4().hex,
        typed=payload,
        envelope=envelope,
        provenance={
            "agent_key": agent_key,
            "extractor_contract": extractor_phase.contract(agent, max_turns=2),
        },
    )
    run_id = str(uuid4())
    step = flow_steps.claim(scope, run_id=run_id, node_id="extract", contract={"extractor": agent_key})
    flow = FlowReview(
        owner_id=scope.owner_id,
        document_id=scope.document_id,
        session_id=scope.session_id,
        turn_id=run_id,
        flow_run_id=run_id,
        step_id=step["step_id"],
        node_id="extract",
        supervisor=Agent(name="Reviewer", instructions="Review the record.", model="test"),
        authenticated_groups=("WB",),
        user_request="Assess this paper.",
        step_provenance={"tool_name": "extract", "flow_id": "fixture", "step": 1},
        execution_context={
            "captured_at": now.isoformat(),
            "source_kind": "flow",
            "flow_id": "fixture",
            "step_id": "extract",
            "agent_key": agent_key,
            "executed_query": "Assess this paper.",
            "document": None,
        },
    )
    attach_agent_cost_identity(flow.supervisor, {"agent_id": "supervisor", "agent_role": "supervisor"})
    await flow.receive(
        envelope,
        resolve_curation_domain_pack_by_id(envelope.domain_pack_id),
        agent_key=agent_key,
        adapter_key=adapter_key,
        tool_name="extract",
        execution_receipt=None,
        context=ValidatorRuntimeContext(
            user_id=scope.owner_id,
            document_id=scope.document_id,
            authenticated_groups=flow.authenticated_groups,
        ),
        source_agent=agent,
    )
    return flow


def install_followup_review(monkeypatch, flow, *, outcome, selection=None, defer=False, error=None):
    """Script the two model responses. Run decisions, follow-up work and selection against Postgres."""
    record = flow.record
    ref = flow.reference(record)
    artifact = ref["artifact_id"]
    context = flow.context(record)
    scope = context.history_scope

    def checkpoint():
        return flow.checkpoint(record)

    (original,) = checkpoint().envelope.extracted_objects
    target = original.metadata["validation_history"]["target_id"]

    def manifest():
        return selections.read_manifest(scope, artifact, episode_id=context.episode_id)

    def decide(action):
        current = manifest()
        (unit,) = current["units"]
        return decisions.record_decisions(
            context,
            checkpoint_request=checkpoint(),
            operation_id=f"{action}-{unit['version']}",
            entries=[
                {
                    "target_id": target,
                    "decision_unit_id": target,
                    "expected_version": unit["version"],
                    "action": action,
                    "reason": "Fixture review decision.",
                    "extraction_ref": current["baseline_sha256"],
                }
            ],
        )

    async def investigate(agent, *, evidence_records, **kwargs):
        # Even an attempt that proposes nothing can have recorded paper evidence.
        evidence_records.append({"evidence_record_id": "new", "verified_quote": "Second synthetic passage."})
        if error is not None:
            raise error
        entry = {
            "entry_id": target,
            "outcome": outcome,
            "assessment": "Follow-up assessment.",
            "remaining_uncertainty": "",
            "proposed_values": [],
            "evidence_record_ids": [],
        }
        if outcome == "additional_information":
            entry["evidence_record_ids"] = ["new"]
        if outcome == "proposed_correction":
            entry["proposed_values"] = [
                {"field_path": "rationale", "value": "Revised rationale.", "evidence_record_ids": []}
            ]
        return {"entries": [entry]}

    async def review(saved):
        deferred = decide("defer")
        extractor = flow.extractor_adapter(context, artifact, checkpoint)
        result = await extractor.request(
            operation_id="recheck",
            parent_decision_id=deferred["decision_id"],
            entry_ids=[target],
            instructions="Check this record.",
        )
        assert result["state"] == "completed"
        if selection is not None:
            adapter = ValidatorAdapter(
                scope,
                artifact,
                context.episode_id,
                ref["plan_ref"],
                authenticated_groups=flow.authenticated_groups,
            )
            await adapter.select_source(
                context,
                checkpoint,
                operation_id="select",
                contribution_ref=result["contributions"][0],
                expected_source_sha=manifest()["source_state_sha256"],
                reason="Explicit review decision.",
                **selection,
            )
        if defer:
            decide("defer")
            return continuation.terminal(
                continuation.inspect(context, {"record_validation_review", "request_targeted_extraction"}),
                [],
                "The record needs curator review.",
            )
        if outcome != "propose_retirement":
            decide("accept")
        return {"state": "completed", "output": "Review finished."}

    monkeypatch.setattr(extractor_phase, "invoke", investigate)
    monkeypatch.setattr(flow, "review_result", review)
    return original


async def finish_and_open(flow):
    await flow.finish_review()
    with store.SessionLocal() as db:
        handoff = await run_flow_curation_handoff(
            extraction_results=[flow.record],
            document_id=flow.document_id,
            runner_user_id=flow.owner_id,
            active_groups=flow.authenticated_groups,
            flow_run_id=flow.flow_run_id,
            origin_session_id=flow.session_id,
            conversation_summary="Fixture flow.",
            db=db,
        )
        (session_id,) = handoff.review_session_ids
        return get_session_workspace(db, session_id, owner_sub=flow.owner_id).workspace


def assert_visible_tag(workspace, flow, original, *, rationale, evidence):
    (candidate,) = workspace.candidates
    assert candidate.projection_ref.envelope_id == flow.record.payload_json["envelope_id"]
    assert candidate.projection_ref.object_id == original.pending_ref_id
    fields = {field.field_key: field.value for field in candidate.draft.fields}
    assert fields["negated"] is original.payload["negated"]
    assert fields["rationale"] == rationale
    assert {anchor.evidence_record_id for anchor in candidate.evidence_anchor_projections} == set(evidence)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tag_flow", "defer"),
    [
        pytest.param(False, False, id="positive"),
        pytest.param(True, False, id="negated"),
        pytest.param(True, True, id="left_pending"),
    ],
    indirect=["tag_flow"],
)
async def test_empty_followup_keeps_first_tag_in_handoff(tag_flow, defer, monkeypatch):
    original = install_followup_review(monkeypatch, tag_flow, outcome="no_new_information", defer=defer)
    workspace = await finish_and_open(tag_flow)
    assert_visible_tag(
        workspace,
        tag_flow,
        original,
        rationale=original.payload["rationale"],
        evidence=original.evidence_record_ids,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tag_flow", "error"),
    [
        pytest.param(False, RuntimeError("fixture provider failure"), id="failed"),
        pytest.param(True, admission.ReviewStopped("cancelled"), id="stopped"),
    ],
    indirect=["tag_flow"],
)
async def test_interrupted_followup_keeps_saved_tag_in_workspace(tag_flow, error, monkeypatch):
    flow = tag_flow
    original = install_followup_review(monkeypatch, flow, outcome=None, error=error)
    with pytest.raises(type(error), match=str(error)):
        await flow.finish_review()
    context = flow.context(flow.record)
    assert not admission.status(context.history_scope, context.episode_id)["ready"]

    # Interrupted flows have no automatic handoff. Open their saved result by its exact scope.
    with store.SessionLocal() as db:
        opened = await bootstrap_document_session(
            flow.document_id,
            CurationDocumentBootstrapRequest(
                adapter_key=flow.record.adapter_key,
                flow_run_id=flow.flow_run_id,
                origin_session_id=flow.session_id,
            ),
            current_user_id=flow.owner_id,
            active_groups=flow.authenticated_groups,
            db=db,
        )
        workspace = get_session_workspace(db, opened.session.session_id, owner_sub=flow.owner_id).workspace
    assert_visible_tag(
        workspace,
        flow,
        original,
        rationale=original.payload["rationale"],
        evidence=original.evidence_record_ids,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tag_flow", "outcome", "selection", "rationale", "evidence"),
    [
        pytest.param(
            False,
            "additional_information",
            {"evidence_ids": ["new"], "field_paths": []},
            "First-pass rationale.",
            ["evidence-1", "new"],
            id="selected-evidence",
        ),
        pytest.param(
            False,
            "proposed_correction",
            {"field_paths": ["rationale"], "evidence_ids": []},
            "Revised rationale.",
            ["evidence-1"],
            id="selected-field",
        ),
    ],
    indirect=["tag_flow"],
)
async def test_selected_followup_updates_existing_tag(
    tag_flow, outcome, selection, rationale, evidence, monkeypatch
):
    original = install_followup_review(monkeypatch, tag_flow, outcome=outcome, selection=selection)
    workspace = await finish_and_open(tag_flow)
    assert_visible_tag(workspace, tag_flow, original, rationale=rationale, evidence=evidence)


@pytest.mark.asyncio
@pytest.mark.parametrize("tag_flow", [True], indirect=True)
async def test_explicit_retirement_removes_tag_from_current_workspace(tag_flow, monkeypatch):
    install_followup_review(
        monkeypatch, tag_flow, outcome="propose_retirement", selection={"retirement_decision": "approve"}
    )
    workspace = await finish_and_open(tag_flow)
    assert not workspace.candidates
    assert len(workspace.retired_records) == 1

"""Persistence tests for Validation Review over-retirement guardrails, follow-up caps, and evidence sync."""

from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from agents.tool_context import ToolContext

from src.lib.curation_workspace.adapter_registry import resolve_curation_domain_pack_by_id
from src.lib.curation_workspace.models import DomainEnvelopeModel
from src.lib.domain_envelopes.persistence import (
    DomainEnvelopeCheckpointRequest,
    load_domain_envelope,
)
from src.lib.domain_packs.validator_dispatch import (
    ValidatorRuntimeContext,
    prepare_validator_dispatch,
)
from src.lib.flows.output_projection import build_flow_output_artifact_bundle
from src.lib.openai_agents.evidence_summary import (
    extract_evidence_records_from_structured_result,
)
from src.lib.validation_history import projection, runtime, selections, store
from src.lib.validation_review import (
    admission,
    extraction_results,
    extraction_scheduling,
    reads,
    work,
)
from src.lib.validation_review.decisions import ReviewContext
from src.lib.validation_review.tools import create_tools
from src.lib.validation_review.validator_adapter import ValidatorAdapter, save_plan
from src.schemas.domain_envelope import CuratableObjectEnvelope, DomainEnvelope, ObjectRef
from tests.integration.persistence.test_chat_review_adapter import (
    migrated as migrated,
    scope as scope,
)
from tests.integration.persistence.test_review_grouped_sources import (
    cancel_reader as cancel_reader,
)


def _ev(eid: str, quote: str, *, page: int = 2, section: str = "Results") -> dict:
    return {
        "evidence_record_id": eid,
        "entity": "item",
        "verified_quote": quote,
        "page": page,
        "section": section,
        "chunk_id": f"chunk-{eid}",
    }


def _build_multi_object_fixture(scope):
    """Project-agnostic multi-object graph: shared Reference + 2 (Mention, Quote, Association) families."""
    pack = resolve_curation_domain_pack_by_id("generic")
    ev1 = _ev("ev-1", "Original Results quote for record 1.", page=3, section="Results")
    ev2 = _ev("ev-2", "Original Results quote for record 2.", page=4, section="Results")
    objects = [
        CuratableObjectEnvelope(
            object_type="SourceReference",
            object_role="validated_reference",
            pending_ref_id="paper-ref-1",
            payload={"title": "Example study"},
            evidence_record_ids=[],
            metadata={"object_role": "validated_reference"},
        ),
        CuratableObjectEnvelope(
            object_type="EntityMention",
            object_role="metadata_only",
            pending_ref_id="entity-mention-1",
            payload={"mention": "Line-A", "source_mentions": ["Line-A"]},
            evidence_record_ids=["ev-1"],
            metadata={"object_role": "metadata_only"},
        ),
        CuratableObjectEnvelope(
            object_type="QuoteEvidence",
            object_role="metadata_only",
            pending_ref_id="quote-1-1",
            payload={
                "evidence_record_id": "ev-1",
                "verified_quote": ev1["verified_quote"],
                "page": 3,
                "section": "Results",
                "chunk_id": "chunk-ev-1",
            },
            evidence_record_ids=["ev-1"],
            metadata={"object_role": "metadata_only"},
        ),
        CuratableObjectEnvelope(
            object_type="EntityAssociation",
            object_role="curatable_unit",
            pending_ref_id="entity-assoc-1",
            payload={
                "label": "Line-A",
                "evidence_record_ids": ["ev-1"],
            },
            object_refs=[
                ObjectRef(pending_ref_id="paper-ref-1", object_type="SourceReference"),
                ObjectRef(pending_ref_id="entity-mention-1", object_type="EntityMention"),
                ObjectRef(pending_ref_id="quote-1-1", object_type="QuoteEvidence"),
            ],
            evidence_record_ids=["ev-1"],
            metadata_refs=[{"metadata_path": "evidence_records[0]", "role": "verified_evidence"}],
            metadata={"object_role": "curatable_unit"},
        ),
        CuratableObjectEnvelope(
            object_type="EntityMention",
            object_role="metadata_only",
            pending_ref_id="entity-mention-2",
            payload={"mention": "Line-B", "source_mentions": ["Line-B"]},
            evidence_record_ids=["ev-2"],
            metadata={"object_role": "metadata_only"},
        ),
        CuratableObjectEnvelope(
            object_type="QuoteEvidence",
            object_role="metadata_only",
            pending_ref_id="quote-2-1",
            payload={
                "evidence_record_id": "ev-2",
                "verified_quote": ev2["verified_quote"],
                "page": 4,
                "section": "Results",
                "chunk_id": "chunk-ev-2",
            },
            evidence_record_ids=["ev-2"],
            metadata={"object_role": "metadata_only"},
        ),
        CuratableObjectEnvelope(
            object_type="EntityAssociation",
            object_role="curatable_unit",
            pending_ref_id="entity-assoc-2",
            payload={
                "label": "Line-B",
                "evidence_record_ids": ["ev-2"],
            },
            object_refs=[
                ObjectRef(pending_ref_id="paper-ref-1", object_type="SourceReference"),
                ObjectRef(pending_ref_id="entity-mention-2", object_type="EntityMention"),
                ObjectRef(pending_ref_id="quote-2-1", object_type="QuoteEvidence"),
            ],
            evidence_record_ids=["ev-2"],
            metadata_refs=[{"metadata_path": "evidence_records[1]", "role": "verified_evidence"}],
            metadata={"object_role": "curatable_unit"},
        ),
    ]
    envelope = DomainEnvelope(
        envelope_id=uuid4().hex,
        domain_pack_id="generic",
        extracted_objects=objects,
        metadata={
            "extraction_metadata": {
                "evidence_records": [ev1, ev2],
            }
        },
    )
    envelope = runtime.capture_extraction(
        scope=scope,
        producer_id=uuid4().hex,
        envelope=envelope,
        typed=envelope.model_dump(mode="json"),
        provenance={},
    )
    runtime_context = ValidatorRuntimeContext(
        user_id=scope.owner_id,
        document_id=scope.document_id,
        authenticated_groups=(),
    )
    plan = prepare_validator_dispatch(envelope, pack, runtime_context=runtime_context)
    plan_ref = save_plan(plan, context=runtime_context)
    aid = plan.history_binding.artifact_id
    ep = plan.envelope.metadata["review_episode_id"]
    sid = admission.create_scope(
        scope,
        operation_id=uuid4().hex,
        kind="document_run",
        targets=len(objects),
        episodes=1,
    )
    admission.attach_episode(scope, artifact_id=aid, episode_id=ep, scope_id=sid)
    request = DomainEnvelopeCheckpointRequest(
        project_key="fixture",
        envelope=plan.envelope,
        expected_revision=0,
        document_id=scope.document_id,
        adapter_key="fixture",
        source_extraction_result_id=uuid4(),
    )

    def checkpoint():
        with store.SessionLocal() as db:
            row = db.get(DomainEnvelopeModel, plan.envelope.envelope_id)
            return (
                request
                if row is None
                else replace(
                    request,
                    envelope=load_domain_envelope(db, plan.envelope.envelope_id),
                    expected_revision=row.revision,
                )
            )

    adapter = ValidatorAdapter(scope, aid, ep, plan_ref, authenticated_groups=())
    targets_by_ref = {
        obj.pending_ref_id: obj.metadata["validation_history"]["target_id"]
        for obj in plan.envelope.extracted_objects
    }
    return SimpleNamespace(
        scope=scope,
        aid=aid,
        ep=ep,
        plan=plan,
        adapter=adapter,
        checkpoint=checkpoint,
        targets=targets_by_ref,
        context=ReviewContext(scope, ep, "supervisor.validation_review"),
    )


def _retain_followup(item, *, target_id: str, outcome: str, new_evidence=(), operation_id=None):
    with store.SessionLocal.begin() as db:
        op = uuid4().hex
        parent = store._append(
            db,
            item.aid,
            operation_id="decision:" + op,
            kind="decision",
            body={
                "actor": {"type": "agent", "id": "supervisor.validation_review"},
                "entries": [{"target_id": target_id, "action": "defer", "reason": "Check Methods"}],
            },
        )
        store._append(
            db,
            item.aid,
            operation_id="episode-disposition:" + op,
            kind="episode_disposition",
            parent_id=item.ep,
            body={"selection_ids": []},
        )
        parent_id = parent.id
    current_obj = next(
        obj.model_dump(mode="json")
        for obj in item.checkpoint().envelope.extracted_objects
        if obj.metadata["validation_history"]["target_id"] == target_id
    )
    receipt = {
        "agent_key": "saved-extractor",
        "execution_receipt": None,
        "contract": {"instructions": "Keep used records."},
    }
    wid = extraction_scheduling.request(
        item.context,
        operation_id=operation_id or f"followup-{uuid4().hex[:8]}",
        parent_decision_id=parent_id,
        entry_ids=[target_id],
        instructions="Check Methods for source and additional quotes.",
        receipt=receipt,
        current_entries={target_id: current_obj},
    )
    claim = work.claim(item.scope, wid)
    assert claim is not None
    work.mark_submitted(item.scope, wid, claim["lease_token"])
    entry = {
        "entry_id": target_id,
        "outcome": outcome,
        "assessment": "Checked full text.",
        "remaining_uncertainty": "Supplement not attached." if outcome != "propose_retirement" else "",
        "proposed_values": [],
        "evidence_record_ids": [e["evidence_record_id"] for e in new_evidence],
    }
    retained = extraction_results.retain(
        item.scope, wid, claim["lease_token"], {"entries": [entry]}, evidence_records=new_evidence
    )
    work.finish(item.scope, wid, claim["lease_token"], outcome=retained)
    return retained["contributions"][0]


async def _invoke_save(item, packet_id, packet_decisions, operation_id="save"):
    tools = create_tools(
        item.context,
        checkpoint_provider=item.checkpoint,
        extractor=AsyncMock(),
        assess_source=AsyncMock(),
        select_source=lambda **arguments: item.adapter.select_source(
            item.context, item.checkpoint, **arguments
        ),
    )
    tool = next(t for t in tools if t.name == "record_validation_review")
    encoded = json.dumps(
        {
            "operation_id": operation_id,
            "packet_id": packet_id,
            "packet_decisions": packet_decisions,
            "entries": None,
        }
    )
    return await tool.on_invoke_tool(
        ToolContext(
            context=None,
            tool_name=tool.name,
            tool_call_id=operation_id,
            tool_arguments=encoded,
        ),
        encoded,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["no_new_information", "unresolved", "additional_information"])
async def test_supervisor_cannot_retire_record_when_followup_did_not_recommend_retirement(
    scope, outcome
):
    item = _build_multi_object_fixture(scope)
    assoc1_tid = item.targets["entity-assoc-1"]
    _retain_followup(item, target_id=assoc1_tid, outcome=outcome)

    packet = reads.review_packet(item.scope, item.ep)
    handles = {r["target_id"]: r["review"][0]["handle"] for r in packet["records"]}
    assoc1_handle = handles[assoc1_tid]

    result = await _invoke_save(
        item,
        packet["packet_id"],
        [
            {
                "handle": assoc1_handle,
                "action": "retire",
                "reason": "Assay lives in supplement.",
                "evidence": None,
                "absence_assessment": None,
                "unresolved_fields": None,
            }
        ],
        operation_id="blocked-retire",
    )
    assert result["state"] == "conflict"
    assert assoc1_handle in result["message"]
    assert "did not recommend retiring" in result["message"]
    assert outcome in result["message"]
    with store.SessionLocal() as db:
        assert store._current(db, item.aid, assoc1_tid)["active"] is True


@pytest.mark.asyncio
async def test_supervisor_cannot_retire_parent_when_supporting_child_followup_did_not_recommend_retirement(
    scope,
):
    item = _build_multi_object_fixture(scope)
    mention1_tid = item.targets["entity-mention-1"]
    assoc1_tid = item.targets["entity-assoc-1"]
    _retain_followup(item, target_id=mention1_tid, outcome="no_new_information")

    packet = reads.review_packet(item.scope, item.ep)
    handles = {r["target_id"]: r["review"][0]["handle"] for r in packet["records"]}
    assoc1_handle = handles[assoc1_tid]

    result = await _invoke_save(
        item,
        packet["packet_id"],
        [
            {
                "handle": assoc1_handle,
                "action": "retire",
                "reason": "No assay in main text.",
                "evidence": None,
                "absence_assessment": None,
                "unresolved_fields": None,
            }
        ],
        operation_id="blocked-parent-retire",
    )
    assert result["state"] == "conflict"
    assert assoc1_handle in result["message"]
    assert "did not recommend retiring" in result["message"]
    with store.SessionLocal() as db:
        assert store._current(db, item.aid, assoc1_tid)["active"] is True
        assert store._current(db, item.aid, mention1_tid)["active"] is True


@pytest.mark.asyncio
async def test_genuine_retirement_and_curator_retirement_remain_permitted(scope):
    item = _build_multi_object_fixture(scope)
    assoc1_tid = item.targets["entity-assoc-1"]
    assoc2_tid = item.targets["entity-assoc-2"]

    # 1) Approved extractor recommendation for assoc-1 succeeds via decide_record_retirement.
    contribution_ref = _retain_followup(item, target_id=assoc1_tid, outcome="propose_retirement")
    with store.SessionLocal() as db:
        digest = selections.source_state_digest(db, item.aid)
    approved = await item.adapter.select_source(
        item.context,
        item.checkpoint,
        operation_id="approve-retire-1",
        contribution_ref=contribution_ref,
        retirement_decision="approve",
        expected_source_sha=digest,
        reason="Extractor confirmed record is outside scope.",
    )
    assert approved["retired"] is True
    with store.SessionLocal() as db:
        assert store._current(db, item.aid, assoc1_tid)["active"] is False

    # 2) Curator can still retire assoc-2 even after a non-retirement follow-up.
    _retain_followup(item, target_id=assoc2_tid, outcome="no_new_information")
    with store.SessionLocal() as db:
        version = store._current(db, item.aid, assoc2_tid)["version"]
    curator = ReviewContext(item.scope, item.ep, item.scope.owner_id, actor_type="curator")
    curator_retired = await item.adapter.select_source(
        curator,
        item.checkpoint,
        operation_id="curator-retire-2",
        retire_target_id=assoc2_tid,
        expected_version=version,
        reason="Curator decided to remove record.",
    )
    assert curator_retired["retired"] is True
    with store.SessionLocal() as db:
        assert store._current(db, item.aid, assoc2_tid)["active"] is False


def test_max_followup_rounds_cap_stops_additional_dispatches_and_updates_availability(
    scope, monkeypatch
):
    monkeypatch.setenv("VALIDATION_REVIEW_MAX_FOLLOWUP_ROUNDS", "1")
    item = _build_multi_object_fixture(scope)
    mention1_tid = item.targets["entity-mention-1"]
    mention2_tid = item.targets["entity-mention-2"]

    _retain_followup(item, target_id=mention1_tid, outcome="no_new_information", operation_id="round-1")

    with store.SessionLocal() as db:
        from src.models.sql.validation_review import ValidationReviewEpisode

        ep_row = db.get(ValidationReviewEpisode, item.ep)
        avail = extraction_scheduling.followup_available(
            db, ep_row, [mention1_tid, mention2_tid], lambda: True
        )
        assert avail == {mention1_tid: False, mention2_tid: False}

    with pytest.raises(admission.ReviewStopped) as stopped:
        _retain_followup(item, target_id=mention2_tid, outcome="no_new_information", operation_id="round-2")
    assert stopped.value.reason == "followup_rounds_exhausted"


@pytest.mark.asyncio
async def test_post_review_evidence_sync_propagates_child_to_parent_payload_quotes_and_export(scope):
    item = _build_multi_object_fixture(scope)
    mention1_tid = item.targets["entity-mention-1"]
    assoc1_tid = item.targets["entity-assoc-1"]
    assoc2_tid = item.targets["entity-assoc-2"]
    ev_methods = _ev("ev-methods", "Methods: Line-A obtained from Supplier X.", page=5, section="Methods")
    ev_ref = _ev("ev-ref", "Ref 53 describes Line-A previously.", page=9, section="References")

    contribution_ref = _retain_followup(
        item,
        target_id=mention1_tid,
        outcome="additional_information",
        new_evidence=[ev_methods, ev_ref],
    )
    with store.SessionLocal() as db:
        digest = selections.source_state_digest(db, item.aid)

    await item.adapter.select_source(
        item.context,
        item.checkpoint,
        operation_id="select-mention1-evidence",
        contribution_ref=contribution_ref,
        field_paths=[],
        evidence_ids=["ev-methods", "ev-ref"],
        expected_source_sha=digest,
        reason="Attach verified Methods and Reference quotes.",
    )

    def _assert_synced(env: DomainEnvelope):
        by_ref = {obj.pending_ref_id: obj for obj in env.extracted_objects}
        mention1 = by_ref["entity-mention-1"]
        assoc1 = by_ref["entity-assoc-1"]
        assoc2 = by_ref["entity-assoc-2"]

        assert mention1.evidence_record_ids == ["ev-1", "ev-methods", "ev-ref"]
        assert assoc1.evidence_record_ids == ["ev-1", "ev-methods", "ev-ref"]
        assert assoc1.payload["evidence_record_ids"] == ["ev-1", "ev-methods", "ev-ref"]

        # Unrelated sibling association is never contaminated.
        assert assoc2.evidence_record_ids == ["ev-2"]
        assert assoc2.payload["evidence_record_ids"] == ["ev-2"]
        assert len([r for r in assoc2.object_refs if r.object_type == "QuoteEvidence"]) == 1

        # All 3 QuoteEvidence objects exist and are linked from assoc1.object_refs.
        quote_refs = [r.pending_ref_id for r in assoc1.object_refs if r.object_type == "QuoteEvidence"]
        assert len(quote_refs) == 3
        quote_eids = [by_ref[ref_id].payload["evidence_record_id"] for ref_id in quote_refs]
        assert quote_eids == ["ev-1", "ev-methods", "ev-ref"]
        assert by_ref[quote_refs[1]].payload["verified_quote"] == ev_methods["verified_quote"]
        assert by_ref[quote_refs[2]].payload["verified_quote"] == ev_ref["verified_quote"]

        # Metadata evidence inventories include original + newly added records.
        ext_ids = [r["evidence_record_id"] for r in env.metadata["extraction_metadata"]["evidence_records"]]
        assert ext_ids == ["ev-1", "ev-2", "ev-methods", "ev-ref"]
        summary_ids = [
            r["evidence_record_id"]
            for r in extract_evidence_records_from_structured_result(
                env.model_dump(mode="json"), payload_evidence="persisted"
            )
        ]
        assert summary_ids == ["ev-1", "ev-2", "ev-methods", "ev-ref"]

    # 1) Immediately after select_source publication.
    published_env = item.checkpoint().envelope
    _assert_synced(published_env)

    # 2) After replaying source_envelope_in_transaction from the original pre-selection envelope.
    replayed_env = projection.read_dispatch_source(item.plan.history_binding, item.plan.envelope)
    _assert_synced(replayed_env)

    # 3) After a subsequent review accept save triggers rebuild_selected_envelope.
    packet = reads.review_packet(item.scope, item.ep)
    accept_decisions = [
        {
            "handle": review_item["handle"],
            "action": "accept",
            "reason": None,
            "evidence": None,
            "absence_assessment": None,
            "unresolved_fields": None,
        }
        for rec in packet["records"]
        for review_item in rec["review"]
    ]
    saved = await _invoke_save(item, packet["packet_id"], accept_decisions, operation_id="accept-all")
    assert saved["ready"] is True
    _assert_synced(item.checkpoint().envelope)

    # 4) CSV/object output projection includes all 3 supporting quotes on assoc-1 and 1 on assoc-2.
    bundle = build_flow_output_artifact_bundle(
        user_id=item.scope.owner_id,
        document_id=item.scope.document_id,
        completed_steps=[
            {
                "step": 1,
                "node_id": "node_1",
                "agent_id": "extractor",
                "agent_name": "Extract",
                "tool_name": "extract",
                "output": item.checkpoint().envelope.model_dump(mode="json"),
            }
        ],
        flow_name="Test Flow",
        output_format="csv",
    )
    rows_by_ref = {
        row["object.pending_ref_id"]: row
        for row in bundle.artifacts[0].rows_by_source["object"]
    }
    assert [e["evidence_record_id"] for e in rows_by_ref["entity-assoc-1"]["object.supporting_evidence"]] == [
        "ev-1",
        "ev-methods",
        "ev-ref",
    ]
    assert [e["evidence_record_id"] for e in rows_by_ref["entity-assoc-2"]["object.supporting_evidence"]] == [
        "ev-2",
    ]
    assert assoc1_tid != assoc2_tid


@pytest.mark.asyncio
async def test_shared_validated_reference_selection_does_not_spray_evidence_to_unrelated_associations(
    scope,
):
    item = _build_multi_object_fixture(scope)
    ref_tid = item.targets["paper-ref-1"]
    ev_paper = _ev("ev-paper", "Paper header quote.", page=1, section="Title")
    contribution_ref = _retain_followup(
        item,
        target_id=ref_tid,
        outcome="additional_information",
        new_evidence=[ev_paper],
    )
    with store.SessionLocal() as db:
        digest = selections.source_state_digest(db, item.aid)
    await item.adapter.select_source(
        item.context,
        item.checkpoint,
        operation_id="select-ref-evidence",
        contribution_ref=contribution_ref,
        field_paths=[],
        evidence_ids=["ev-paper"],
        expected_source_sha=digest,
        reason="Attach paper metadata quote.",
    )
    by_ref = {obj.pending_ref_id: obj for obj in item.checkpoint().envelope.extracted_objects}
    assert by_ref["paper-ref-1"].evidence_record_ids == ["ev-paper"]
    assert by_ref["entity-assoc-1"].evidence_record_ids == ["ev-1"]
    assert by_ref["entity-assoc-2"].evidence_record_ids == ["ev-2"]


@pytest.mark.asyncio
async def test_supervisor_cannot_retire_record_when_followup_exhausted_without_contribution(scope):
    item = _build_multi_object_fixture(scope)
    assoc1_tid = item.targets["entity-assoc-1"]
    # Simulate extraction_execution hitting MaxTurnsExceeded: followup request admitted
    # and work finished with followup_turns_exhausted, but NO extraction_contribution saved.
    with store.SessionLocal.begin() as db:
        op = uuid4().hex
        parent = store._append(
            db,
            item.aid,
            operation_id="decision:" + op,
            kind="decision",
            body={
                "actor": {"type": "agent", "id": "supervisor.validation_review"},
                "entries": [{"target_id": assoc1_tid, "action": "defer", "reason": "Check Methods"}],
            },
        )
        store._append(
            db,
            item.aid,
            operation_id="episode-disposition:" + op,
            kind="episode_disposition",
            parent_id=item.ep,
            body={"selection_ids": []},
        )
        parent_id = parent.id
    current_obj = next(
        obj.model_dump(mode="json")
        for obj in item.checkpoint().envelope.extracted_objects
        if obj.metadata["validation_history"]["target_id"] == assoc1_tid
    )
    wid = extraction_scheduling.request(
        item.context,
        operation_id="exhausted-followup",
        parent_decision_id=parent_id,
        entry_ids=[assoc1_tid],
        instructions="Check Methods.",
        receipt={"agent_key": "saved-extractor", "execution_receipt": None, "contract": {"instructions": "Keep."}},
        current_entries={assoc1_tid: current_obj},
    )
    claim = work.claim(item.scope, wid)
    assert claim is not None
    work.mark_submitted(item.scope, wid, claim["lease_token"])
    work.finish(
        item.scope,
        wid,
        claim["lease_token"],
        outcome={"state": "not_applied", "code": "followup_turns_exhausted", "contributions": []},
    )

    packet = reads.review_packet(item.scope, item.ep)
    handles = {r["target_id"]: r["review"][0]["handle"] for r in packet["records"]}
    result = await _invoke_save(
        item,
        packet["packet_id"],
        [
            {
                "handle": handles[assoc1_tid],
                "action": "retire",
                "reason": "Follow-up exhausted turns.",
                "evidence": None,
                "absence_assessment": None,
                "unresolved_fields": None,
            }
        ],
        operation_id="retire-after-exhausted-followup",
    )
    assert result["state"] == "conflict"
    assert handles[assoc1_tid] in result["message"]
    assert "without producing a retirement recommendation" in result["message"]
    with store.SessionLocal() as db:
        assert store._current(db, item.aid, assoc1_tid)["active"] is True


@pytest.mark.asyncio
async def test_supervisor_cannot_retire_when_propose_retirement_is_unselectable(scope):
    item = _build_multi_object_fixture(scope)
    assoc1_tid = item.targets["entity-assoc-1"]
    # Cite a nonexistent evidence_record_id so extraction_results.retain marks the
    # propose_retirement contribution selectable=False (invalid_evidence_reference).
    with store.SessionLocal.begin() as db:
        op = uuid4().hex
        parent = store._append(
            db,
            item.aid,
            operation_id="decision:" + op,
            kind="decision",
            body={
                "actor": {"type": "agent", "id": "supervisor.validation_review"},
                "entries": [{"target_id": assoc1_tid, "action": "defer", "reason": "Check scope"}],
            },
        )
        store._append(
            db,
            item.aid,
            operation_id="episode-disposition:" + op,
            kind="episode_disposition",
            parent_id=item.ep,
            body={"selection_ids": []},
        )
        parent_id = parent.id
    current_obj = next(
        obj.model_dump(mode="json")
        for obj in item.checkpoint().envelope.extracted_objects
        if obj.metadata["validation_history"]["target_id"] == assoc1_tid
    )
    wid = extraction_scheduling.request(
        item.context,
        operation_id="unselectable-retire-followup",
        parent_decision_id=parent_id,
        entry_ids=[assoc1_tid],
        instructions="Check scope.",
        receipt={"agent_key": "saved-extractor", "execution_receipt": None, "contract": {"instructions": "Keep."}},
        current_entries={assoc1_tid: current_obj},
    )
    claim = work.claim(item.scope, wid)
    assert claim is not None
    work.mark_submitted(item.scope, wid, claim["lease_token"])
    retained = extraction_results.retain(
        item.scope,
        wid,
        claim["lease_token"],
        {
            "entries": [
                {
                    "entry_id": assoc1_tid,
                    "outcome": "propose_retirement",
                    "assessment": "Outside scope.",
                    "remaining_uncertainty": "",
                    "proposed_values": [],
                    "evidence_record_ids": ["missing-evidence-id"],
                }
            ]
        },
        evidence_records=[],
    )
    assert retained["not_selectable"][0]["structural_failure"] == "invalid_evidence_reference"
    work.finish(item.scope, wid, claim["lease_token"], outcome=retained)

    packet = reads.review_packet(item.scope, item.ep)
    handles = {r["target_id"]: r["review"][0]["handle"] for r in packet["records"]}
    result = await _invoke_save(
        item,
        packet["packet_id"],
        [
            {
                "handle": handles[assoc1_tid],
                "action": "retire",
                "reason": "Try direct retire.",
                "evidence": None,
                "absence_assessment": None,
                "unresolved_fields": None,
            }
        ],
        operation_id="retire-unselectable",
    )
    assert result["state"] == "conflict"
    assert "not selectable" in result["message"]
    with store.SessionLocal() as db:
        assert store._current(db, item.aid, assoc1_tid)["active"] is True


@pytest.mark.asyncio
async def test_derived_quote_objects_preserve_workspace_revalidation_readiness(scope):
    item = _build_multi_object_fixture(scope)
    mention1_tid = item.targets["entity-mention-1"]
    ev_methods = _ev("ev-methods", "Methods: Line-A obtained from Supplier X.", page=5, section="Methods")
    contribution_ref = _retain_followup(
        item,
        target_id=mention1_tid,
        outcome="additional_information",
        new_evidence=[ev_methods],
    )
    with store.SessionLocal() as db:
        digest = selections.source_state_digest(db, item.aid)
    await item.adapter.select_source(
        item.context,
        item.checkpoint,
        operation_id="select-mention1-for-revalidate",
        contribution_ref=contribution_ref,
        field_paths=[],
        evidence_ids=["ev-methods"],
        expected_source_sha=digest,
        reason="Attach Methods quote.",
    )
    # Complete initial review episode.
    packet = reads.review_packet(item.scope, item.ep)
    accept_decisions = [
        {
            "handle": review_item["handle"],
            "action": "accept",
            "reason": None,
            "evidence": None,
            "absence_assessment": None,
            "unresolved_fields": None,
        }
        for rec in packet["records"]
        for review_item in rec["review"]
    ]
    saved = await _invoke_save(item, packet["packet_id"], accept_decisions, operation_id="complete-initial")
    assert saved["ready"] is True

    # Start a subsequent workspace revalidation episode (scoped on entity-assoc-1) after
    # derived quote materialization: must NOT create an unreviewable historical_review_unknown blocker.
    published_env = item.checkpoint().envelope
    assert len([o for o in published_env.extracted_objects if o.object_type == "QuoteEvidence"]) == 3
    reval_env = selections.declare_envelope_episode(
        item.plan.history_binding,
        published_env,
        [],
        episode_key=f"reval-scoped-{uuid4().hex[:8]}",
        review_object_ids={"entity-assoc-1"},
    )
    reval_ep_id = reval_env.metadata["review_episode_id"]
    reval_manifest = selections.read_manifest(item.scope, item.aid, episode_id=reval_ep_id)
    assert not any(b["code"] == "historical_review_unknown" for b in reval_manifest["blockers"])
    # Accept the scoped record and confirm full manifest readiness.
    assoc1_unit = next(
        u for u in reval_manifest["units"] if u["target_id"] == item.targets["entity-assoc-1"]
    )
    with store.SessionLocal.begin() as db:
        selections.decide_episode_in_transaction(
            db,
            item.scope,
            item.aid,
            episode_id=reval_ep_id,
            operation_id="accept-reval-scoped",
            actor={"type": "agent", "id": "supervisor.validation_review"},
            entries=[
                {
                    "target_id": assoc1_unit["target_id"],
                    "expected_version": assoc1_unit["version"],
                    "action": "accept",
                    "subject": "baseline",
                    "reason": "Re-accepted with new Methods evidence.",
                }
            ],
        )
    after_scoped = selections.read_manifest(item.scope, item.aid, episode_id=reval_ep_id)
    assert after_scoped["ready"] is True

    # Also verify a full (unscoped) subsequent episode has zero unreviewable quote blockers.
    full_env = selections.declare_envelope_episode(
        item.plan.history_binding,
        published_env,
        [],
        episode_key=f"reval-full-{uuid4().hex[:8]}",
    )
    full_ep_id = full_env.metadata["review_episode_id"]
    full_manifest = selections.read_manifest(item.scope, item.aid, episode_id=full_ep_id)
    assert not any(b["code"] == "historical_review_unknown" for b in full_manifest["blockers"])


@pytest.mark.asyncio
async def test_child_sync_does_not_invalidate_parent_pending_proposal_from_same_followup(scope):
    item = _build_multi_object_fixture(scope)
    mention1_tid = item.targets["entity-mention-1"]
    assoc1_tid = item.targets["entity-assoc-1"]
    ev_child = _ev("ev-child", "Methods quote for mention.", page=5, section="Methods")
    ev_parent = _ev("ev-parent", "Table quote for association label.", page=6, section="Results")

    # Single follow-up covering BOTH mention1 (child) and assoc1 (parent).
    with store.SessionLocal.begin() as db:
        op = uuid4().hex
        parent = store._append(
            db,
            item.aid,
            operation_id="decision:" + op,
            kind="decision",
            body={
                "actor": {"type": "agent", "id": "supervisor.validation_review"},
                "entries": [
                    {"target_id": mention1_tid, "action": "defer", "reason": "Check mention"},
                    {"target_id": assoc1_tid, "action": "defer", "reason": "Check assoc"},
                ],
            },
        )
        store._append(
            db,
            item.aid,
            operation_id="episode-disposition:" + op,
            kind="episode_disposition",
            parent_id=item.ep,
            body={"selection_ids": []},
        )
        parent_id = parent.id

    env_now = item.checkpoint().envelope
    entries_by_tid = {
        obj.metadata["validation_history"]["target_id"]: obj.model_dump(mode="json")
        for obj in env_now.extracted_objects
    }
    wid = extraction_scheduling.request(
        item.context,
        operation_id="shared-followup-child-and-parent",
        parent_decision_id=parent_id,
        entry_ids=[mention1_tid, assoc1_tid],
        instructions="Check mention and association.",
        receipt={"agent_key": "saved-extractor", "execution_receipt": None, "contract": {"instructions": "Keep."}},
        current_entries={mention1_tid: entries_by_tid[mention1_tid], assoc1_tid: entries_by_tid[assoc1_tid]},
    )
    claim = work.claim(item.scope, wid)
    assert claim is not None
    work.mark_submitted(item.scope, wid, claim["lease_token"])
    retained = extraction_results.retain(
        item.scope,
        wid,
        claim["lease_token"],
        {
            "entries": [
                {
                    "entry_id": mention1_tid,
                    "outcome": "additional_information",
                    "assessment": "Found Methods quote.",
                    "remaining_uncertainty": "",
                    "proposed_values": [],
                    "evidence_record_ids": ["ev-child"],
                },
                {
                    "entry_id": assoc1_tid,
                    "outcome": "additional_information",
                    "assessment": "Clarified association label.",
                    "remaining_uncertainty": "",
                    "proposed_values": [
                        {
                            "field_path": "label",
                            "value": "Line-A-clarified",
                            "evidence_record_ids": ["ev-parent"],
                        }
                    ],
                    "evidence_record_ids": ["ev-parent"],
                },
            ]
        },
        evidence_records=[ev_child, ev_parent],
    )
    work.finish(item.scope, wid, claim["lease_token"], outcome=retained)
    child_ref, parent_ref = retained["contributions"]

    # 1) Select child FIRST — syncs ev-child onto assoc1.
    with store.SessionLocal() as db:
        digest1 = selections.source_state_digest(db, item.aid)
    await item.adapter.select_source(
        item.context,
        item.checkpoint,
        operation_id="select-child-first",
        contribution_ref=child_ref,
        field_paths=[],
        evidence_ids=["ev-child"],
        expected_source_sha=digest1,
        reason="Attach child Methods quote.",
    )

    # 2) Select parent SECOND from the SAME follow-up — must succeed (not fail stale check)!
    with store.SessionLocal() as db:
        digest2 = selections.source_state_digest(db, item.aid)
    await item.adapter.select_source(
        item.context,
        item.checkpoint,
        operation_id="select-parent-second",
        contribution_ref=parent_ref,
        field_paths=["label"],
        evidence_ids=["ev-parent"],
        expected_source_sha=digest2,
        reason="Apply clarified label and quote.",
    )

    by_ref = {obj.pending_ref_id: obj for obj in item.checkpoint().envelope.extracted_objects}
    assoc1 = by_ref["entity-assoc-1"]
    assert assoc1.payload["label"] == "Line-A-clarified"
    assert assoc1.evidence_record_ids == ["ev-1", "ev-child", "ev-parent"]
    assert assoc1.payload["evidence_record_ids"] == ["ev-1", "ev-child", "ev-parent"]


@pytest.mark.asyncio
async def test_separate_child_followup_invalidates_parent_retirement_and_selection_proposals(
    scope, monkeypatch
):
    monkeypatch.setenv("VALIDATION_REVIEW_MAX_FOLLOWUP_ROUNDS", "4")
    item = _build_multi_object_fixture(scope)
    mention1_tid = item.targets["entity-mention-1"]
    assoc1_tid = item.targets["entity-assoc-1"]
    assoc2_tid = item.targets["entity-assoc-2"]
    mention2_tid = item.targets["entity-mention-2"]
    ev_child1 = _ev("ev-child-sep-1", "Methods quote proving assoc1 in-scope.", page=5, section="Methods")
    ev_child2 = _ev("ev-child-sep-2", "Methods quote for assoc2.", page=6, section="Methods")

    # 1) Follow-up A recommends retiring assoc1; separate follow-up B adds evidence to mention1.
    retire_ref = _retain_followup(
        item, target_id=assoc1_tid, outcome="propose_retirement", operation_id="req-parent-retire"
    )
    child1_ref = _retain_followup(
        item,
        target_id=mention1_tid,
        outcome="additional_information",
        new_evidence=[ev_child1],
        operation_id="req-child-evidence-1",
    )
    with store.SessionLocal() as db:
        digest1 = selections.source_state_digest(db, item.aid)
    await item.adapter.select_source(
        item.context,
        item.checkpoint,
        operation_id="select-child-sep-1",
        contribution_ref=child1_ref,
        field_paths=[],
        evidence_ids=["ev-child-sep-1"],
        expected_source_sha=digest1,
        reason="Attach new child evidence.",
    )
    # Approving outdated retirement proposal A must fail because assoc1 now has new evidence!
    with store.SessionLocal() as db:
        digest2 = selections.source_state_digest(db, item.aid)
    with pytest.raises(store.HistoryConflict, match="The entry changed after this retirement proposal"):
        await item.adapter.select_source(
            item.context,
            item.checkpoint,
            operation_id="approve-stale-retire",
            contribution_ref=retire_ref,
            retirement_decision="approve",
            expected_source_sha=digest2,
            reason="Attempt stale retirement approval.",
        )

    # 2) Separate follow-up requests for parent selection (assoc2) vs child sync (mention2) must
    #    also fail the stale check (only same-request child sync is tolerated).
    ev_parent2 = _ev("ev-parent-sep-2", "Results quote for assoc2.", page=7, section="Results")
    parent2_ref = _retain_followup(
        item,
        target_id=assoc2_tid,
        outcome="additional_information",
        new_evidence=[ev_parent2],
        operation_id="req-parent-select-2",
    )
    child2_ref = _retain_followup(
        item,
        target_id=mention2_tid,
        outcome="additional_information",
        new_evidence=[ev_child2],
        operation_id="req-child-evidence-2",
    )
    with store.SessionLocal() as db:
        digest3 = selections.source_state_digest(db, item.aid)
    await item.adapter.select_source(
        item.context,
        item.checkpoint,
        operation_id="select-child-sep-2",
        contribution_ref=child2_ref,
        field_paths=[],
        evidence_ids=["ev-child-sep-2"],
        expected_source_sha=digest3,
        reason="Attach child evidence from separate request.",
    )
    with store.SessionLocal() as db:
        digest4 = selections.source_state_digest(db, item.aid)
    with pytest.raises(store.HistoryConflict, match="The entry changed after this extractor proposal"):
        await item.adapter.select_source(
            item.context,
            item.checkpoint,
            operation_id="select-stale-parent-2",
            contribution_ref=parent2_ref,
            field_paths=[],
            evidence_ids=["ev-parent-sep-2"],
            expected_source_sha=digest4,
            reason="Attempt stale parent selection from separate request.",
        )


@pytest.mark.asyncio
async def test_indexed_evidence_replacement_reconciles_ordered_equality(scope, monkeypatch):
    monkeypatch.setenv("VALIDATION_REVIEW_EXTRACTION_ATTEMPTS_PER_ENTRY", "3")
    item = _build_multi_object_fixture(scope)
    assoc1_tid = item.targets["entity-assoc-1"]
    ev_b = _ev("ev-b", "Additional verified quote B.", page=6, section="Methods")

    with store.SessionLocal.begin() as db:
        op = uuid4().hex
        parent = store._append(
            db,
            item.aid,
            operation_id="decision:" + op,
            kind="decision",
            body={
                "actor": {"type": "agent", "id": "supervisor.validation_review"},
                "entries": [{"target_id": assoc1_tid, "action": "defer", "reason": "Check evidence"}],
            },
        )
        store._append(
            db,
            item.aid,
            operation_id="episode-disposition:" + op,
            kind="episode_disposition",
            parent_id=item.ep,
            body={"selection_ids": []},
        )
        parent_id = parent.id

    current_obj = next(
        obj.model_dump(mode="json")
        for obj in item.checkpoint().envelope.extracted_objects
        if obj.metadata["validation_history"]["target_id"] == assoc1_tid
    )
    orig_ev1_tid = current_obj["metadata"]["validation_history"]["elements"]["evidence_record_ids"][0]
    wid = extraction_scheduling.request(
        item.context,
        operation_id="indexed-evidence-edit",
        parent_decision_id=parent_id,
        entry_ids=[assoc1_tid],
        instructions="Check evidence.",
        receipt={"agent_key": "saved-extractor", "execution_receipt": None, "contract": {"instructions": "Keep."}},
        current_entries={assoc1_tid: current_obj},
    )
    claim = work.claim(item.scope, wid)
    assert claim is not None
    work.mark_submitted(item.scope, wid, claim["lease_token"])
    retained = extraction_results.retain(
        item.scope,
        wid,
        claim["lease_token"],
        {
            "entries": [
                {
                    "entry_id": assoc1_tid,
                    "outcome": "additional_information",
                    "assessment": "Proposed indexed evidence update.",
                    "remaining_uncertainty": "",
                    "proposed_values": [
                        {
                            "field_path": "evidence_record_ids[0]",
                            "value": "ev-b",
                            "evidence_record_ids": ["ev-b"],
                        }
                    ],
                    "evidence_record_ids": ["ev-b"],
                }
            ]
        },
        evidence_records=[ev_b],
    )
    work.finish(item.scope, wid, claim["lease_token"], outcome=retained)
    contribution_ref = retained["contributions"][0]

    with store.SessionLocal() as db:
        digest = selections.source_state_digest(db, item.aid)
    await item.adapter.select_source(
        item.context,
        item.checkpoint,
        operation_id="select-indexed-evidence",
        contribution_ref=contribution_ref,
        field_paths=["evidence_record_ids[0]"],
        evidence_ids=["ev-b"],
        expected_source_sha=digest,
        reason="Apply indexed evidence update.",
    )

    for env in (
        item.checkpoint().envelope,
        projection.read_dispatch_source(item.plan.history_binding, item.plan.envelope),
    ):
        assoc1 = next(o for o in env.extracted_objects if o.pending_ref_id == "entity-assoc-1")
        assert assoc1.evidence_record_ids == ["ev-1", "ev-b"]
        assert assoc1.payload["evidence_record_ids"] == ["ev-1", "ev-b"]
        elem_tids = assoc1.metadata["validation_history"]["elements"]["evidence_record_ids"]
        assert elem_tids[0] == orig_ev1_tid
        assert elem_tids[1] != orig_ev1_tid
    ev_b_tid = elem_tids[1]
    with store.SessionLocal() as db:
        assert store._current(db, item.aid, orig_ev1_tid)["active"] is True
        assert store._current(db, item.aid, ev_b_tid)["active"] is True

    # Case 2: [ev-1, ev-b] with indexed proposal changing index 0 to ev-b (proposed [ev-b, ev-b])
    # must preserve BOTH orig_ev1_tid for ev-1 AND ev_b_tid for ev-b without retiring either!
    updated_obj = next(
        obj.model_dump(mode="json")
        for obj in item.checkpoint().envelope.extracted_objects
        if obj.metadata["validation_history"]["target_id"] == assoc1_tid
    )
    # Use a fresh curator round so assoc1 has a follow-up attempt available.
    with store.SessionLocal.begin() as db:
        op2 = uuid4().hex
        parent2 = store._append(
            db,
            item.aid,
            operation_id="decision:" + op2,
            kind="decision",
            body={
                "actor": {"type": "agent", "id": "supervisor.validation_review"},
                "entries": [{"target_id": assoc1_tid, "action": "defer", "reason": "Re-check evidence"}],
            },
        )
        store._append(
            db,
            item.aid,
            operation_id="episode-disposition:" + op2,
            kind="episode_disposition",
            parent_id=item.ep,
            body={"selection_ids": []},
        )
        parent2_id = parent2.id

    wid2 = extraction_scheduling.request(
        item.context,
        operation_id="indexed-evidence-duplicate-edit",
        parent_decision_id=parent2_id,
        entry_ids=[assoc1_tid],
        instructions="Re-check evidence.",
        receipt={"agent_key": "saved-extractor", "execution_receipt": None, "contract": {"instructions": "Keep."}},
        current_entries={assoc1_tid: updated_obj},
    )
    claim2 = work.claim(item.scope, wid2)
    assert claim2 is not None
    work.mark_submitted(item.scope, wid2, claim2["lease_token"])
    retained2 = extraction_results.retain(
        item.scope,
        wid2,
        claim2["lease_token"],
        {
            "entries": [
                {
                    "entry_id": assoc1_tid,
                    "outcome": "additional_information",
                    "assessment": "Overwrite index 0 with ev-b.",
                    "remaining_uncertainty": "",
                    "proposed_values": [
                        {
                            "field_path": "evidence_record_ids[0]",
                            "value": "ev-b",
                            "evidence_record_ids": ["ev-b"],
                        }
                    ],
                    "evidence_record_ids": ["ev-b"],
                }
            ]
        },
        evidence_records=[ev_b],
    )
    work.finish(item.scope, wid2, claim2["lease_token"], outcome=retained2)
    with store.SessionLocal() as db:
        digest2 = selections.source_state_digest(db, item.aid)
    await item.adapter.select_source(
        item.context,
        item.checkpoint,
        operation_id="select-indexed-duplicate-evidence",
        contribution_ref=retained2["contributions"][0],
        field_paths=["evidence_record_ids[0]"],
        evidence_ids=["ev-b"],
        expected_source_sha=digest2,
        reason="Apply duplicate indexed evidence update.",
    )
    for env in (
        item.checkpoint().envelope,
        projection.read_dispatch_source(item.plan.history_binding, item.plan.envelope),
    ):
        assoc1 = next(o for o in env.extracted_objects if o.pending_ref_id == "entity-assoc-1")
        assert assoc1.evidence_record_ids == ["ev-1", "ev-b"]
        assert assoc1.payload["evidence_record_ids"] == ["ev-1", "ev-b"]
        assert assoc1.metadata["validation_history"]["elements"]["evidence_record_ids"] == [
            orig_ev1_tid,
            ev_b_tid,
        ]
    with store.SessionLocal() as db:
        assert store._current(db, item.aid, orig_ev1_tid)["active"] is True
        assert store._current(db, item.aid, ev_b_tid)["active"] is True


@pytest.mark.asyncio
async def test_direct_parent_selection_then_child_sync_replays_from_intermediate_checkpoint(scope):
    item = _build_multi_object_fixture(scope)
    mention1_tid = item.targets["entity-mention-1"]
    assoc1_tid = item.targets["entity-assoc-1"]
    ev_c1 = _ev("ev-c1", "Direct parent quote C1.", page=5, section="Methods")
    ev_c2 = _ev("ev-c2", "Child-synced quote C2.", page=6, section="Methods")

    # 1) Direct selection on parent (C1).
    c1_ref = _retain_followup(
        item, target_id=assoc1_tid, outcome="additional_information", new_evidence=[ev_c1], operation_id="op-c1"
    )
    with store.SessionLocal() as db:
        digest1 = selections.source_state_digest(db, item.aid)
    await item.adapter.select_source(
        item.context,
        item.checkpoint,
        operation_id="select-parent-c1",
        contribution_ref=c1_ref,
        field_paths=[],
        evidence_ids=["ev-c1"],
        expected_source_sha=digest1,
        reason="Attach direct parent evidence C1.",
    )
    intermediate_env = item.checkpoint().envelope

    # 2) Child selection (C2) syncing ev-c2 to parent.
    c2_ref = _retain_followup(
        item, target_id=mention1_tid, outcome="additional_information", new_evidence=[ev_c2], operation_id="op-c2"
    )
    with store.SessionLocal() as db:
        digest2 = selections.source_state_digest(db, item.aid)
    await item.adapter.select_source(
        item.context,
        item.checkpoint,
        operation_id="select-child-c2",
        contribution_ref=c2_ref,
        field_paths=[],
        evidence_ids=["ev-c2"],
        expected_source_sha=digest2,
        reason="Attach child evidence C2.",
    )

    # Replay from the INTERMEDIATE post-C1 envelope (which already carries selected_extractor_contribution=C1).
    replayed = projection.read_dispatch_source(item.plan.history_binding, intermediate_env)
    assoc1 = next(o for o in replayed.extracted_objects if o.pending_ref_id == "entity-assoc-1")
    assert assoc1.evidence_record_ids == ["ev-1", "ev-c1", "ev-c2"]
    assert assoc1.payload["evidence_record_ids"] == ["ev-1", "ev-c1", "ev-c2"]


@pytest.mark.asyncio
async def test_shared_metadata_object_does_not_propagate_evidence_to_multiple_referrers(scope):
    """A metadata_only object referenced by multiple assertions must not spray evidence across them."""
    pack = resolve_curation_domain_pack_by_id("generic")
    ev1 = _ev("ev-1", "Shared quote.", page=3, section="Results")
    ev_extra = _ev("ev-extra", "Extra quote attached to shared metadata.", page=4, section="Methods")
    objects = [
        CuratableObjectEnvelope(
            object_type="SharedQuote",
            object_role="metadata_only",
            pending_ref_id="shared-meta-1",
            payload={"evidence_record_id": "ev-1", "verified_quote": ev1["verified_quote"]},
            evidence_record_ids=["ev-1"],
            metadata={"object_role": "metadata_only"},
        ),
        CuratableObjectEnvelope(
            object_type="EntityAssociation",
            object_role="curatable_unit",
            pending_ref_id="assoc-1",
            payload={"label": "A", "evidence_record_ids": ["ev-1"]},
            object_refs=[ObjectRef(pending_ref_id="shared-meta-1", object_type="SharedQuote")],
            evidence_record_ids=["ev-1"],
            metadata={"object_role": "curatable_unit"},
        ),
        CuratableObjectEnvelope(
            object_type="EntityAssociation",
            object_role="curatable_unit",
            pending_ref_id="assoc-2",
            payload={"label": "B", "evidence_record_ids": ["ev-1"]},
            object_refs=[ObjectRef(pending_ref_id="shared-meta-1", object_type="SharedQuote")],
            evidence_record_ids=["ev-1"],
            metadata={"object_role": "curatable_unit"},
        ),
    ]
    envelope = DomainEnvelope(
        envelope_id=uuid4().hex,
        domain_pack_id="generic",
        extracted_objects=objects,
        metadata={"extraction_metadata": {"evidence_records": [ev1]}},
    )
    envelope = runtime.capture_extraction(
        scope=scope,
        producer_id=uuid4().hex,
        envelope=envelope,
        typed=envelope.model_dump(mode="json"),
        provenance={},
    )
    runtime_context = ValidatorRuntimeContext(
        user_id=scope.owner_id,
        document_id=scope.document_id,
        authenticated_groups=(),
    )
    plan = prepare_validator_dispatch(envelope, pack, runtime_context=runtime_context)
    plan_ref = save_plan(plan, context=runtime_context)
    aid = plan.history_binding.artifact_id
    ep = plan.envelope.metadata["review_episode_id"]
    sid = admission.create_scope(
        scope, operation_id=uuid4().hex, kind="document_run", targets=len(objects), episodes=1
    )
    admission.attach_episode(scope, artifact_id=aid, episode_id=ep, scope_id=sid)
    request = DomainEnvelopeCheckpointRequest(
        project_key="fixture",
        envelope=plan.envelope,
        expected_revision=0,
        document_id=scope.document_id,
        adapter_key="fixture",
        source_extraction_result_id=uuid4(),
    )

    def checkpoint():
        with store.SessionLocal() as db:
            row = db.get(DomainEnvelopeModel, plan.envelope.envelope_id)
            return (
                request
                if row is None
                else replace(
                    request,
                    envelope=load_domain_envelope(db, plan.envelope.envelope_id),
                    expected_revision=row.revision,
                )
            )

    item = SimpleNamespace(
        scope=scope,
        aid=aid,
        ep=ep,
        plan=plan,
        adapter=ValidatorAdapter(scope, aid, ep, plan_ref, authenticated_groups=()),
        checkpoint=checkpoint,
        targets={
            obj.pending_ref_id: obj.metadata["validation_history"]["target_id"]
            for obj in plan.envelope.extracted_objects
        },
        context=ReviewContext(scope, ep, "supervisor.validation_review"),
    )
    shared_tid = item.targets["shared-meta-1"]
    contribution_ref = _retain_followup(
        item, target_id=shared_tid, outcome="additional_information", new_evidence=[ev_extra]
    )
    with store.SessionLocal() as db:
        digest = selections.source_state_digest(db, item.aid)
    await item.adapter.select_source(
        item.context,
        item.checkpoint,
        operation_id="select-shared-meta",
        contribution_ref=contribution_ref,
        field_paths=[],
        evidence_ids=["ev-extra"],
        expected_source_sha=digest,
        reason="Attach quote to shared metadata.",
    )
    by_ref = {obj.pending_ref_id: obj for obj in item.checkpoint().envelope.extracted_objects}
    assert by_ref["shared-meta-1"].evidence_record_ids == ["ev-1", "ev-extra"]
    assert by_ref["assoc-1"].evidence_record_ids == ["ev-1"]
    assert by_ref["assoc-1"].payload["evidence_record_ids"] == ["ev-1"]
    assert by_ref["assoc-2"].evidence_record_ids == ["ev-1"]
    assert by_ref["assoc-2"].payload["evidence_record_ids"] == ["ev-1"]


@pytest.mark.asyncio
async def test_allele_pack_post_review_evidence_sync_satisfies_allele_builder_contract(scope):
    """Real allele domain-pack regression: mention evidence sync satisfies validate_allele_builder_objects."""
    from agr_ai_curation_alliance.domain_packs.allele.conversion import (
        ALLELE_ASSOCIATION_KIND,
        ALLELE_ASSOCIATION_LINKML_SCHEMA_ID,
        ALLELE_DOMAIN_PACK_ID,
        validate_allele_builder_objects,
    )
    from src.lib.openai_agents.models import (
        AlleleExtractionResultEnvelope as RuntimeAlleleExtractionResultEnvelope,
    )
    from src.schemas.models.base import EvidenceRecord
    from src.schemas.models.domain_envelope_extraction import ExtractionEnvelopeMetadata
    from src.schemas.domain_envelope import DefinitionState, SchemaRef

    pack = resolve_curation_domain_pack_by_id(ALLELE_DOMAIN_PACK_ID)
    assert pack is not None
    ev1 = _ev("ev-allele-1", "Results: Mice carrying Cd8a-/- were analyzed.", page=3, section="Results")
    ev2 = _ev("ev-allele-2", "Methods: Cd8a-/- mice were obtained from Supplier X.", page=6, section="Methods")
    objects = [
        CuratableObjectEnvelope(
            object_type="Reference",
            object_role="validated_reference",
            pending_ref_id="paper-ref-1",
            definition_state=DefinitionState.IN_DEVELOPMENT,
            payload={"title": "Allele study"},
            evidence_record_ids=[],
            metadata={"object_role": "validated_reference"},
        ),
        CuratableObjectEnvelope(
            object_type="AlleleMention",
            object_role="metadata_only",
            pending_ref_id="allele-mention-1",
            definition_state=DefinitionState.IN_DEVELOPMENT,
            payload={"mention": {"symbol": "Cd8a-/-"}, "source_mentions": ["Cd8a-/-"]},
            evidence_record_ids=["ev-allele-1"],
            metadata={"object_role": "metadata_only"},
        ),
        CuratableObjectEnvelope(
            object_type="EvidenceQuote",
            object_role="metadata_only",
            pending_ref_id="evidence-quote-1",
            definition_state=DefinitionState.IN_DEVELOPMENT,
            payload={
                "evidence_record_id": "ev-allele-1",
                "verified_quote": ev1["verified_quote"],
                "page": 3,
                "section": "Results",
                "chunk_id": "chunk-ev-allele-1",
            },
            evidence_record_ids=["ev-allele-1"],
            metadata={"object_role": "metadata_only"},
        ),
        CuratableObjectEnvelope(
            object_type="AllelePaperEvidenceAssociation",
            object_role="curatable_unit",
            pending_ref_id="allele-assoc-1",
            definition_state=DefinitionState.IN_DEVELOPMENT,
            schema_ref=SchemaRef(schema_id=ALLELE_ASSOCIATION_LINKML_SCHEMA_ID),
            payload={
                "association_kind": ALLELE_ASSOCIATION_KIND,
                "resolution_state": "unresolved",
                "lookup_outcome": "not_validated",
                "evidence_record_ids": ["ev-allele-1"],
            },
            object_refs=[
                ObjectRef(pending_ref_id="paper-ref-1", object_type="Reference"),
                ObjectRef(pending_ref_id="allele-mention-1", object_type="AlleleMention"),
                ObjectRef(pending_ref_id="evidence-quote-1", object_type="EvidenceQuote"),
            ],
            evidence_record_ids=["ev-allele-1"],
            metadata_refs=[{"metadata_path": "evidence_records[0]", "role": "verified_evidence"}],
            metadata={
                "object_role": "curatable_unit",
                "write_behavior": {"status": "blocked"},
                "export_behavior": {"status": "blocked"},
            },
        ),
    ]
    envelope = DomainEnvelope(
        envelope_id=uuid4().hex,
        domain_pack_id=ALLELE_DOMAIN_PACK_ID,
        extracted_objects=objects,
        metadata={
            "evidence_records": [ev1],
            "extraction_metadata": {"evidence_records": [ev1]},
        },
    )
    envelope = runtime.capture_extraction(
        scope=scope,
        producer_id=uuid4().hex,
        envelope=envelope,
        typed=envelope.model_dump(mode="json"),
        provenance={},
    )
    runtime_context = ValidatorRuntimeContext(
        user_id=scope.owner_id,
        document_id=scope.document_id,
        authenticated_groups=(),
    )
    plan = prepare_validator_dispatch(envelope, pack, runtime_context=runtime_context)
    plan_ref = save_plan(plan, context=runtime_context)
    aid = plan.history_binding.artifact_id
    ep = plan.envelope.metadata["review_episode_id"]
    sid = admission.create_scope(
        scope, operation_id=uuid4().hex, kind="document_run", targets=len(objects), episodes=1
    )
    admission.attach_episode(scope, artifact_id=aid, episode_id=ep, scope_id=sid)
    request = DomainEnvelopeCheckpointRequest(
        project_key="allele",
        envelope=plan.envelope,
        expected_revision=0,
        document_id=scope.document_id,
        adapter_key="allele",
        source_extraction_result_id=uuid4(),
    )

    def checkpoint():
        with store.SessionLocal() as db:
            row = db.get(DomainEnvelopeModel, plan.envelope.envelope_id)
            return (
                request
                if row is None
                else replace(
                    request,
                    envelope=load_domain_envelope(db, plan.envelope.envelope_id),
                    expected_revision=row.revision,
                )
            )

    item = SimpleNamespace(
        scope=scope,
        aid=aid,
        ep=ep,
        plan=plan,
        adapter=ValidatorAdapter(scope, aid, ep, plan_ref, authenticated_groups=()),
        checkpoint=checkpoint,
        targets={
            obj.pending_ref_id: obj.metadata["validation_history"]["target_id"]
            for obj in plan.envelope.extracted_objects
        },
        context=ReviewContext(scope, ep, "supervisor.validation_review"),
    )
    mention_tid = item.targets["allele-mention-1"]
    contribution_ref = _retain_followup(
        item, target_id=mention_tid, outcome="additional_information", new_evidence=[ev2]
    )
    with store.SessionLocal() as db:
        digest = selections.source_state_digest(db, item.aid)
    await item.adapter.select_source(
        item.context,
        item.checkpoint,
        operation_id="select-allele-mention-evidence",
        contribution_ref=contribution_ref,
        field_paths=[],
        evidence_ids=["ev-allele-2"],
        expected_source_sha=digest,
        reason="Attach Methods evidence quote to AlleleMention.",
    )

    published = item.checkpoint().envelope
    replayed = projection.read_dispatch_source(item.plan.history_binding, item.plan.envelope)
    for env in (published, replayed):
        runtime_output = RuntimeAlleleExtractionResultEnvelope(
            curatable_objects=env.extracted_objects,
            metadata=ExtractionEnvelopeMetadata(
                evidence_records=[
                    EvidenceRecord.model_validate(rec)
                    for rec in env.metadata["evidence_records"]
                ]
            ),
        )
        assert validate_allele_builder_objects(runtime_output) == ()
        assoc = next(o for o in env.extracted_objects if o.object_type == "AllelePaperEvidenceAssociation")
        assert assoc.evidence_record_ids == ["ev-allele-1", "ev-allele-2"]
        assert assoc.payload["evidence_record_ids"] == ["ev-allele-1", "ev-allele-2"]
        assert len([r for r in assoc.object_refs if r.object_type == "EvidenceQuote"]) == 2


@pytest.mark.asyncio
async def test_post_review_evidence_sync_on_directly_selected_owner_updates_payload_and_quotes(scope):
    item = _build_multi_object_fixture(scope)
    assoc1_tid = item.targets["entity-assoc-1"]
    ev_methods = _ev("ev-direct", "Methods: Direct quote for association 1.", page=6, section="Methods")
    contribution_ref = _retain_followup(
        item,
        target_id=assoc1_tid,
        outcome="additional_information",
        new_evidence=[ev_methods],
    )
    with store.SessionLocal() as db:
        digest = selections.source_state_digest(db, item.aid)
    await item.adapter.select_source(
        item.context,
        item.checkpoint,
        operation_id="select-assoc1-direct-evidence",
        contribution_ref=contribution_ref,
        field_paths=[],
        evidence_ids=["ev-direct"],
        expected_source_sha=digest,
        reason="Attach verified Methods quote directly on owner.",
    )
    for env in (
        item.checkpoint().envelope,
        projection.read_dispatch_source(item.plan.history_binding, item.plan.envelope),
    ):
        by_ref = {obj.pending_ref_id: obj for obj in env.extracted_objects}
        assoc1 = by_ref["entity-assoc-1"]
        assert assoc1.evidence_record_ids == ["ev-1", "ev-direct"]
        assert assoc1.payload["evidence_record_ids"] == ["ev-1", "ev-direct"]
        quote_refs = [r.pending_ref_id for r in assoc1.object_refs if r.object_type == "QuoteEvidence"]
        assert len(quote_refs) == 2
        assert [by_ref[ref_id].payload["evidence_record_id"] for ref_id in quote_refs] == [
            "ev-1",
            "ev-direct",
        ]


@pytest.mark.asyncio
async def test_whole_list_evidence_addition_preserves_planned_target_relationship_and_label_routing(
    scope, monkeypatch
):
    from src.lib.domain_packs.evidence_scope import EvidenceRecordView
    from src.lib.validation_history.evidence_labels import projected_evidence_record

    item = _build_multi_object_fixture(scope)
    assoc1_tid = item.targets["entity-assoc-1"]
    ev_b = {
        **_ev("ev-b-whole", "Verified Methods quote for evidence_record_ids[1].", page=6, section="Methods"),
        "field_paths": ["evidence_record_ids[1]"],
    }
    with store.SessionLocal.begin() as db:
        op = uuid4().hex
        parent = store._append(
            db,
            item.aid,
            operation_id="decision:" + op,
            kind="decision",
            body={
                "actor": {"type": "agent", "id": "supervisor.validation_review"},
                "entries": [{"target_id": assoc1_tid, "action": "defer", "reason": "Check evidence list"}],
            },
        )
        store._append(
            db,
            item.aid,
            operation_id="episode-disposition:" + op,
            kind="episode_disposition",
            parent_id=item.ep,
            body={"selection_ids": []},
        )
        parent_id = parent.id

    current_obj = next(
        obj.model_dump(mode="json")
        for obj in item.checkpoint().envelope.extracted_objects
        if obj.metadata["validation_history"]["target_id"] == assoc1_tid
    )
    orig_vh = current_obj["metadata"]["validation_history"]
    orig_ev1_tid = orig_vh["elements"]["evidence_record_ids"][0]
    ev_field_tid = orig_vh["fields"]["evidence_record_ids"]
    wid = extraction_scheduling.request(
        item.context,
        operation_id="whole-list-evidence-add",
        parent_decision_id=parent_id,
        entry_ids=[assoc1_tid],
        instructions="Add verified Methods quote to evidence_record_ids.",
        receipt={"agent_key": "saved-extractor", "execution_receipt": None, "contract": {"instructions": "Keep."}},
        current_entries={assoc1_tid: current_obj},
    )
    claim = work.claim(item.scope, wid)
    assert claim is not None
    work.mark_submitted(item.scope, wid, claim["lease_token"])
    retained = extraction_results.retain(
        item.scope,
        wid,
        claim["lease_token"],
        {
            "entries": [
                {
                    "entry_id": assoc1_tid,
                    "outcome": "additional_information",
                    "assessment": "Appended Methods evidence.",
                    "remaining_uncertainty": "",
                    "proposed_values": [
                        {
                            "field_path": "evidence_record_ids",
                            "value": ["ev-1", "ev-b-whole"],
                            "evidence_record_ids": ["ev-b-whole"],
                            "collection_mappings": [
                                {
                                    "collection_path": "evidence_record_ids",
                                    "source_collection_id": ev_field_tid,
                                    "items": [
                                        {
                                            "item_key": "keep-ev-1",
                                            "relationship": "retain",
                                            "predecessor_ids": [orig_ev1_tid],
                                            "reason": "Retain original evidence.",
                                        },
                                        {
                                            "item_key": "add-ev-b",
                                            "relationship": "add",
                                            "predecessor_ids": [],
                                            "reason": "Add new Methods evidence.",
                                        },
                                    ],
                                    "retired_item_ids": [],
                                    "retirement_reason": "",
                                }
                            ],
                        }
                    ],
                    "evidence_record_ids": ["ev-b-whole"],
                }
            ]
        },
        evidence_records=[ev_b],
    )
    work.finish(item.scope, wid, claim["lease_token"], outcome=retained)
    contribution_ref = retained["contributions"][0]

    with store.SessionLocal() as db:
        digest = selections.source_state_digest(db, item.aid)
    res = await item.adapter.select_source(
        item.context,
        item.checkpoint,
        operation_id="select-whole-list-add",
        contribution_ref=contribution_ref,
        field_paths=["evidence_record_ids"],
        evidence_ids=["ev-b-whole"],
        expected_source_sha=digest,
        reason="Apply whole-list retain + add.",
    )
    with store.SessionLocal() as db:
        sel_fact = store._fact(db, item.aid, res["selection_id"], kind="extraction_source_selection")
        sel_body = store._content(db, sel_fact)
        added_rel = next(r for r in sel_body["relationships"] if r["item_key"] == "add-ev-b")
        planned_new_tid = added_rel["target_id"]
        assert sel_body["retired_ids"] == []
        assert store._current(db, item.aid, orig_ev1_tid)["active"] is True
        assert store._current(db, item.aid, planned_new_tid)["active"] is True

    for env in (
        item.checkpoint().envelope,
        projection.read_dispatch_source(item.plan.history_binding, item.plan.envelope),
    ):
        assoc1 = next(o for o in env.extracted_objects if o.pending_ref_id == "entity-assoc-1")
        assert assoc1.evidence_record_ids == ["ev-1", "ev-b-whole"]
        assert assoc1.payload["evidence_record_ids"] == ["ev-1", "ev-b-whole"]
        vh = assoc1.metadata["validation_history"]
        assert vh["elements"]["evidence_record_ids"] == [orig_ev1_tid, planned_new_tid]
        projected = projected_evidence_record(
            EvidenceRecordView(record=ev_b, field_paths=("evidence_record_ids[1]",)),
            vh,
            {},
            whole_record=False,
        )
        assert projected is not None
        assert projected.field_paths == ("evidence_record_ids[1]",)

    # Reorder + add: [ev-1, ev-b2] proposed as [ev-b2, ev-1, ev-c2] with
    # ev-c2 tagged evidence_record_ids[0] (referring to ev-b2 in the proposal).
    # Reconciliation orders [ev-1, ev-b2, ev-c2], so ev-c2 must stay anchored
    # to tid_evb2 and project to evidence_record_ids[1] after replay!
    monkeypatch.setenv("VALIDATION_REVIEW_EXTRACTION_ATTEMPTS_PER_ENTRY", "3")
    item2 = _build_multi_object_fixture(scope)
    assoc_tid = item2.targets["entity-assoc-1"]
    ev_b2 = _ev("ev-b2", "Second evidence quote.", page=5, section="Methods")
    ev_c2 = {
        **_ev("ev-c2", "Quote anchored to ev-b2 at proposed index 0.", page=6, section="Methods"),
        "field_paths": ["evidence_record_ids[0]"],
    }
    # First attach ev_b2 so assoc has [ev-1, ev-b2].
    c_b2 = _retain_followup(
        item2, target_id=assoc_tid, outcome="additional_information", new_evidence=[ev_b2], operation_id="add-b2"
    )
    with store.SessionLocal() as db:
        d_b2 = selections.source_state_digest(db, item2.aid)
    await item2.adapter.select_source(
        item2.context,
        item2.checkpoint,
        operation_id="sel-b2",
        contribution_ref=c_b2,
        field_paths=[],
        evidence_ids=["ev-b2"],
        expected_source_sha=d_b2,
        reason="Attach ev-b2.",
    )
    obj_now = next(
        o.model_dump(mode="json")
        for o in item2.checkpoint().envelope.extracted_objects
        if o.metadata["validation_history"]["target_id"] == assoc_tid
    )
    vh_now = obj_now["metadata"]["validation_history"]
    tid_ev1, tid_evb2 = vh_now["elements"]["evidence_record_ids"]
    fld_tid = vh_now["fields"]["evidence_record_ids"]
    with store.SessionLocal.begin() as db:
        op_r2 = uuid4().hex
        p_r2 = store._append(
            db,
            item2.aid,
            operation_id="decision:" + op_r2,
            kind="decision",
            body={
                "actor": {"type": "agent", "id": "supervisor.validation_review"},
                "entries": [{"target_id": assoc_tid, "action": "defer", "reason": "Reorder check"}],
            },
        )
        store._append(
            db,
            item2.aid,
            operation_id="episode-disposition:" + op_r2,
            kind="episode_disposition",
            parent_id=item2.ep,
            body={"selection_ids": []},
        )
        p_r2_id = p_r2.id
    wid_r = extraction_scheduling.request(
        item2.context,
        operation_id="whole-list-reorder-add",
        parent_decision_id=p_r2_id,
        entry_ids=[assoc_tid],
        instructions="Reorder and add ev-c2.",
        receipt={"agent_key": "saved-extractor", "execution_receipt": None, "contract": {"instructions": "Keep."}},
        current_entries={assoc_tid: obj_now},
    )
    claim_r = work.claim(scope, wid_r)
    assert claim_r is not None
    work.mark_submitted(scope, wid_r, claim_r["lease_token"])
    ret_r = extraction_results.retain(
        scope,
        wid_r,
        claim_r["lease_token"],
        {
            "entries": [
                {
                    "entry_id": assoc_tid,
                    "outcome": "additional_information",
                    "assessment": "Reordered [ev-b2, ev-1, ev-c2].",
                    "remaining_uncertainty": "",
                    "proposed_values": [
                        {
                            "field_path": "evidence_record_ids",
                            "value": ["ev-b2", "ev-1", "ev-c2"],
                            "evidence_record_ids": ["ev-c2"],
                            "collection_mappings": [
                                {
                                    "collection_path": "evidence_record_ids",
                                    "source_collection_id": fld_tid,
                                    "items": [
                                        {
                                            "item_key": "move-b2",
                                            "relationship": "retain",
                                            "predecessor_ids": [tid_evb2],
                                            "reason": "Move ev-b2 first.",
                                        },
                                        {
                                            "item_key": "move-ev1",
                                            "relationship": "retain",
                                            "predecessor_ids": [tid_ev1],
                                            "reason": "Move ev-1 second.",
                                        },
                                        {
                                            "item_key": "add-c2",
                                            "relationship": "add",
                                            "predecessor_ids": [],
                                            "reason": "Add ev-c2.",
                                        },
                                    ],
                                    "retired_item_ids": [],
                                    "retirement_reason": "",
                                }
                            ],
                        }
                    ],
                    "evidence_record_ids": ["ev-c2"],
                }
            ]
        },
        evidence_records=[ev_c2],
    )
    work.finish(scope, wid_r, claim_r["lease_token"], outcome=ret_r)
    with store.SessionLocal() as db:
        d_r = selections.source_state_digest(db, item2.aid)
    await item2.adapter.select_source(
        item2.context,
        item2.checkpoint,
        operation_id="select-whole-list-reorder-add",
        contribution_ref=ret_r["contributions"][0],
        field_paths=["evidence_record_ids"],
        evidence_ids=["ev-c2"],
        expected_source_sha=d_r,
        reason="Apply reorder + add.",
    )
    for env in (
        item2.checkpoint().envelope,
        projection.read_dispatch_source(item2.plan.history_binding, item2.plan.envelope),
    ):
        assoc_r = next(o for o in env.extracted_objects if o.pending_ref_id == "entity-assoc-1")
        assert assoc_r.evidence_record_ids == ["ev-1", "ev-b2", "ev-c2"]
        assert assoc_r.payload["evidence_record_ids"] == ["ev-1", "ev-b2", "ev-c2"]
        vh_r = assoc_r.metadata["validation_history"]
        assert vh_r["elements"]["evidence_record_ids"][:2] == [tid_ev1, tid_evb2]
        assert vh_r["evidence_label_anchors"]["ev-c2"]["evidence_record_ids[0]"]["target_id"] == tid_evb2
        proj_c2 = projected_evidence_record(
            EvidenceRecordView(record=ev_c2, field_paths=("evidence_record_ids[0]",)),
            vh_r,
            {},
            whole_record=False,
        )
        assert proj_c2 is not None
        assert proj_c2.field_paths == ("evidence_record_ids[1]",)


@pytest.mark.asyncio
async def test_evidence_only_freshness_guards_parents_without_payload_evidence_list(
    scope, monkeypatch
):
    """Parents lacking payload.evidence_record_ids still enforce top-level evidence freshness."""
    monkeypatch.setenv("VALIDATION_REVIEW_MAX_FOLLOWUP_ROUNDS", "6")
    pack = resolve_curation_domain_pack_by_id("generic")
    ev1 = _ev("ev-plain-1", "Original quote.", page=2, section="Results")
    ev_child_sep = _ev("ev-plain-child-sep", "Separate request child quote.", page=3, section="Methods")
    ev_parent_sep = _ev("ev-plain-parent-sep", "Separate request parent quote.", page=3, section="Results")
    ev_child_same = _ev("ev-plain-child-same", "Same request child quote.", page=4, section="Methods")
    ev_parent_same = _ev("ev-plain-parent-same", "Same request parent quote.", page=5, section="Methods")
    objects = [
        CuratableObjectEnvelope(
            object_type="EntityMention",
            object_role="metadata_only",
            pending_ref_id="plain-mention-1",
            payload={"mention": "Plain-A"},
            evidence_record_ids=["ev-plain-1"],
            metadata={"object_role": "metadata_only"},
        ),
        CuratableObjectEnvelope(
            object_type="EntityAssociation",
            object_role="curatable_unit",
            pending_ref_id="plain-assoc-1",
            payload={"label": "Plain-A"},
            object_refs=[ObjectRef(pending_ref_id="plain-mention-1", object_type="EntityMention")],
            evidence_record_ids=["ev-plain-1"],
            metadata={"object_role": "curatable_unit"},
        ),
        CuratableObjectEnvelope(
            object_type="EntityMention",
            object_role="metadata_only",
            pending_ref_id="plain-mention-2",
            payload={"mention": "Plain-B"},
            evidence_record_ids=["ev-plain-1"],
            metadata={"object_role": "metadata_only"},
        ),
        CuratableObjectEnvelope(
            object_type="EntityAssociation",
            object_role="curatable_unit",
            pending_ref_id="plain-assoc-2",
            payload={"label": "Plain-B"},
            object_refs=[ObjectRef(pending_ref_id="plain-mention-2", object_type="EntityMention")],
            evidence_record_ids=["ev-plain-1"],
            metadata={"object_role": "curatable_unit"},
        ),
        CuratableObjectEnvelope(
            object_type="EntityMention",
            object_role="metadata_only",
            pending_ref_id="plain-mention-3",
            payload={"mention": "Plain-C"},
            evidence_record_ids=["ev-plain-1"],
            metadata={"object_role": "metadata_only"},
        ),
        CuratableObjectEnvelope(
            object_type="EntityAssociation",
            object_role="curatable_unit",
            pending_ref_id="plain-assoc-3",
            payload={"label": "Plain-C"},
            object_refs=[ObjectRef(pending_ref_id="plain-mention-3", object_type="EntityMention")],
            evidence_record_ids=["ev-plain-1"],
            metadata={"object_role": "curatable_unit"},
        ),
    ]
    envelope = DomainEnvelope(
        envelope_id=uuid4().hex,
        domain_pack_id="generic",
        extracted_objects=objects,
        metadata={"extraction_metadata": {"evidence_records": [ev1]}},
    )
    envelope = runtime.capture_extraction(
        scope=scope,
        producer_id=uuid4().hex,
        envelope=envelope,
        typed=envelope.model_dump(mode="json"),
        provenance={},
    )
    runtime_context = ValidatorRuntimeContext(
        user_id=scope.owner_id, document_id=scope.document_id, authenticated_groups=()
    )
    plan = prepare_validator_dispatch(envelope, pack, runtime_context=runtime_context)
    plan_ref = save_plan(plan, context=runtime_context)
    aid = plan.history_binding.artifact_id
    ep = plan.envelope.metadata["review_episode_id"]
    sid = admission.create_scope(
        scope, operation_id=uuid4().hex, kind="document_run", targets=len(objects), episodes=1
    )
    admission.attach_episode(scope, artifact_id=aid, episode_id=ep, scope_id=sid)
    request = DomainEnvelopeCheckpointRequest(
        project_key="fixture",
        envelope=plan.envelope,
        expected_revision=0,
        document_id=scope.document_id,
        adapter_key="fixture",
        source_extraction_result_id=uuid4(),
    )

    def checkpoint():
        with store.SessionLocal() as db:
            row = db.get(DomainEnvelopeModel, plan.envelope.envelope_id)
            return (
                request
                if row is None
                else replace(
                    request,
                    envelope=load_domain_envelope(db, plan.envelope.envelope_id),
                    expected_revision=row.revision,
                )
            )

    item = SimpleNamespace(
        scope=scope,
        aid=aid,
        ep=ep,
        plan=plan,
        adapter=ValidatorAdapter(scope, aid, ep, plan_ref, authenticated_groups=()),
        checkpoint=checkpoint,
        targets={
            obj.pending_ref_id: obj.metadata["validation_history"]["target_id"]
            for obj in plan.envelope.extracted_objects
        },
        context=ReviewContext(scope, ep, "supervisor.validation_review"),
    )
    m1, a1 = item.targets["plain-mention-1"], item.targets["plain-assoc-1"]
    m2, a2 = item.targets["plain-mention-2"], item.targets["plain-assoc-2"]
    m3, a3 = item.targets["plain-mention-3"], item.targets["plain-assoc-3"]

    # 1) Separate requests: parent1 retirement proposal must fail after child1 sync.
    retire_ref = _retain_followup(item, target_id=a1, outcome="propose_retirement", operation_id="plain-retire-1")
    child1_ref = _retain_followup(
        item,
        target_id=m1,
        outcome="additional_information",
        new_evidence=[ev_child_sep],
        operation_id="plain-child-1",
    )
    with store.SessionLocal() as db:
        d1 = selections.source_state_digest(db, item.aid)
    await item.adapter.select_source(
        item.context,
        item.checkpoint,
        operation_id="select-plain-child-1",
        contribution_ref=child1_ref,
        field_paths=[],
        evidence_ids=["ev-plain-child-sep"],
        expected_source_sha=d1,
        reason="Attach child evidence.",
    )
    with store.SessionLocal() as db:
        d2 = selections.source_state_digest(db, item.aid)
    with pytest.raises(store.HistoryConflict, match="The entry changed after this retirement proposal"):
        await item.adapter.select_source(
            item.context,
            item.checkpoint,
            operation_id="approve-stale-plain-retire",
            contribution_ref=retire_ref,
            retirement_decision="approve",
            expected_source_sha=d2,
            reason="Attempt stale retire on plain parent.",
        )

    # 2) Separate requests: parent3 selection proposal must ALSO fail after child3 sync.
    parent3_ref = _retain_followup(
        item,
        target_id=a3,
        outcome="additional_information",
        new_evidence=[ev_parent_sep],
        operation_id="plain-parent-3",
    )
    child3_ref = _retain_followup(
        item,
        target_id=m3,
        outcome="additional_information",
        new_evidence=[ev_child_sep],
        operation_id="plain-child-3",
    )
    with store.SessionLocal() as db:
        d3_sep = selections.source_state_digest(db, item.aid)
    await item.adapter.select_source(
        item.context,
        item.checkpoint,
        operation_id="select-plain-child-3",
        contribution_ref=child3_ref,
        field_paths=[],
        evidence_ids=["ev-plain-child-sep"],
        expected_source_sha=d3_sep,
        reason="Attach child evidence from separate request.",
    )
    with store.SessionLocal() as db:
        d4_sep = selections.source_state_digest(db, item.aid)
    with pytest.raises(store.HistoryConflict, match="The entry changed after this extractor proposal"):
        await item.adapter.select_source(
            item.context,
            item.checkpoint,
            operation_id="select-stale-plain-parent-3",
            contribution_ref=parent3_ref,
            field_paths=[],
            evidence_ids=["ev-plain-parent-sep"],
            expected_source_sha=d4_sep,
            reason="Attempt stale selection on plain parent.",
        )

    # 3) Same follow-up request on plain-mention-2 + plain-assoc-2: child first, then parent succeeds.
    with store.SessionLocal.begin() as db:
        op = uuid4().hex
        p = store._append(
            db,
            item.aid,
            operation_id="decision:" + op,
            kind="decision",
            body={
                "actor": {"type": "agent", "id": "supervisor.validation_review"},
                "entries": [
                    {"target_id": m2, "action": "defer", "reason": "Check mention 2"},
                    {"target_id": a2, "action": "defer", "reason": "Check assoc 2"},
                ],
            },
        )
        store._append(
            db,
            item.aid,
            operation_id="episode-disposition:" + op,
            kind="episode_disposition",
            parent_id=item.ep,
            body={"selection_ids": []},
        )
        parent_dec_id = p.id
    env_now = item.checkpoint().envelope
    by_tid = {
        o.metadata["validation_history"]["target_id"]: o.model_dump(mode="json")
        for o in env_now.extracted_objects
    }
    wid = extraction_scheduling.request(
        item.context,
        operation_id="plain-same-req",
        parent_decision_id=parent_dec_id,
        entry_ids=[m2, a2],
        instructions="Check mention 2 and assoc 2.",
        receipt={"agent_key": "saved-extractor", "execution_receipt": None, "contract": {"instructions": "Keep."}},
        current_entries={m2: by_tid[m2], a2: by_tid[a2]},
    )
    claim = work.claim(item.scope, wid)
    assert claim is not None
    work.mark_submitted(item.scope, wid, claim["lease_token"])
    retained = extraction_results.retain(
        item.scope,
        wid,
        claim["lease_token"],
        {
            "entries": [
                {
                    "entry_id": m2,
                    "outcome": "additional_information",
                    "assessment": "Found child quote.",
                    "remaining_uncertainty": "",
                    "proposed_values": [],
                    "evidence_record_ids": ["ev-plain-child-same"],
                },
                {
                    "entry_id": a2,
                    "outcome": "additional_information",
                    "assessment": "Clarified label.",
                    "remaining_uncertainty": "",
                    "proposed_values": [
                        {
                            "field_path": "label",
                            "value": "Plain-B-updated",
                            "evidence_record_ids": ["ev-plain-parent-same"],
                        }
                    ],
                    "evidence_record_ids": ["ev-plain-parent-same"],
                },
            ]
        },
        evidence_records=[ev_child_same, ev_parent_same],
    )
    work.finish(item.scope, wid, claim["lease_token"], outcome=retained)
    c_m2, c_a2 = retained["contributions"]

    with store.SessionLocal() as db:
        d3 = selections.source_state_digest(db, item.aid)
    await item.adapter.select_source(
        item.context,
        item.checkpoint,
        operation_id="select-plain-m2",
        contribution_ref=c_m2,
        field_paths=[],
        evidence_ids=["ev-plain-child-same"],
        expected_source_sha=d3,
        reason="Attach same-request child evidence.",
    )
    with store.SessionLocal() as db:
        d4 = selections.source_state_digest(db, item.aid)
    await item.adapter.select_source(
        item.context,
        item.checkpoint,
        operation_id="select-plain-a2",
        contribution_ref=c_a2,
        field_paths=["label"],
        evidence_ids=["ev-plain-parent-same"],
        expected_source_sha=d4,
        reason="Apply same-request parent selection.",
    )
    a2_obj = next(o for o in item.checkpoint().envelope.extracted_objects if o.pending_ref_id == "plain-assoc-2")
    assert a2_obj.payload["label"] == "Plain-B-updated"
    assert a2_obj.evidence_record_ids == ["ev-plain-1", "ev-plain-child-same", "ev-plain-parent-same"]

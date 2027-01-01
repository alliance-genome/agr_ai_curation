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

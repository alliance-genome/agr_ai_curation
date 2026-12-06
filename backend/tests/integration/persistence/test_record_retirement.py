"""Retirement preserves source history and requires an exact extractor proposal."""
from copy import deepcopy

import pytest

from src.lib.validation_history import store, selections
from src.lib.validation_review import extraction_results, extraction_scheduling, work
from src.lib.validation_review.decisions import ReviewContext
from src.lib.validation_review.record_retirement import decide_in_transaction
from tests.integration.persistence.test_chat_review_adapter import planned as planned, scope as scope, migrated as migrated
from tests.integration.persistence.test_extraction_followup_admission import request_args


def proposal(item, *, malformed=False):
    args = request_args(item)
    context = ReviewContext(item.scope, item.ep, "supervisor")
    wid = extraction_scheduling.request(context, **args)
    claim = work.claim(item.scope, wid)
    assert claim is not None
    work.mark_submitted(item.scope, wid, claim["lease_token"])
    entry = {"entry_id": args["entry_ids"][0], "outcome": "propose_retirement",
        "assessment": "This item is outside the requested scope.",
        "remaining_uncertainty": "Absence alone is not evidence of non-use.",
        "proposed_values": [], "evidence_record_ids": []}
    if malformed:
        entry["proposed_values"] = [{"field_path": "entries", "value": [],
            "evidence_record_ids": [], "collection_mappings": [{"collection_path": "entries",
                "source_collection_id": None, "items": [], "retired_item_ids": args["entry_ids"],
                "retirement_reason": "Not part of this experiment"}]}]
    retained = extraction_results.retain(item.scope, wid, claim["lease_token"],
        {"entries": [entry]}, evidence_records=[])
    work.finish(item.scope, wid, claim["lease_token"], outcome=retained)
    return context, retained["contributions"][0], args["entry_ids"][0]


def decide(db, item, context, ref, decision, *, publish=None, operation_id="disposition"):
    return decide_in_transaction(db, context, operation_id=operation_id,
        contribution_ref=ref, retirement_decision=decision,
        expected_source_sha=selections.source_state_digest(db, item.aid),
        reason="Assessed the proposed scope and uncertainty", source_envelope=item.plan.envelope,
        rebuild_inputs=lambda db, envelope: {},
        publish=publish or (lambda *args: {}))


@pytest.mark.parametrize("decision", ["approve", "decline"])
def test_explicit_decision_preserves_original_and_siblings(planned, decision):
    item = planned
    baseline = deepcopy(store.read_baseline(item.scope, item.aid))
    context, ref, target = proposal(item)
    projected = []
    with store.SessionLocal.begin() as db:
        before = store._current(db, item.aid, target)
        result = decide(db, item, context, ref, decision,
            publish=lambda db, envelope, *args: projected.append(envelope) or {})
        state = store._current(db, item.aid, target)
        assert state["active"] is (decision == "decline")
        if decision == "decline":
            assert state == before
            assert projected == []
        else:
            assert all(obj.metadata["validation_history"]["target_id"] != target
                       for obj in projected[0].extracted_objects)
            fact = store._fact(db, item.aid, result["decision_id"])
            assert fact.parent_id == ref["fact_id"]
    assert store.read_baseline(item.scope, item.aid) == baseline


def test_curator_authority_blocks_retirement_without_writes(planned):
    item = planned
    context, ref, target = proposal(item)
    store.apply_decisions(item.scope, item.aid, operation_id="curator-review",
        actor={"type": "curator", "id": item.scope.owner_id}, entries=[{
            "target_id": target, "expected_version": 0, "action": "defer", "reason": "Keep for review"}])
    with store.SessionLocal.begin() as db:
        state = store._current(db, item.aid, target)
        digest = selections.source_state_digest(db, item.aid)
        with pytest.raises(store.HistoryConflict, match="Curator authority"):
            decide(db, item, context, ref, "approve")
        assert store._current(db, item.aid, target) == state
        assert selections.source_state_digest(db, item.aid) == digest


def test_malformed_incident_is_retained_but_cannot_retire(planned):
    item = planned
    context, ref, target = proposal(item, malformed=True)
    retained = store.read_fact(item.scope, item.aid, ref["fact_id"])["content"]
    assert retained["selectable"] is False
    assert retained["structural_failure"] == "invalid_proposal_structure"
    assert retained["proposal"]["remaining_uncertainty"]
    with store.SessionLocal.begin() as db:
        from src.lib.validation_review.source_selection import StructuralRefusal
        with pytest.raises(StructuralRefusal) as refused:
            decide(db, item, context, ref, "approve")
        assert refused.value.issues == retained["structural_issues"]
        assert store._current(db, item.aid, target)["active"] is True


@pytest.mark.asyncio
async def test_adapter_publishes_empty_projection_and_exact_replay(planned):
    from tests.integration.persistence.test_chat_review_adapter import checkpoint_provider
    item = planned
    context, ref, target = proposal(item)
    checkpoint = checkpoint_provider(item)
    with store.SessionLocal() as db:
        digest = selections.source_state_digest(db, item.aid)
    arguments = dict(operation_id="retire-through-adapter", contribution_ref=ref,
        retirement_decision="approve", expected_source_sha=digest, reason="Outside requested task")
    result = await item.adapter.select_source(context, checkpoint, **arguments)
    assert result["retired"] is True
    assert checkpoint().envelope.extracted_objects == []
    assert result["publication"]["ready"] is True
    assert await item.adapter.select_source(context, checkpoint, **arguments) == result
    with store.SessionLocal() as db:
        manifest = selections.manifest_in_transaction(db, item.scope, item.aid, episode_id=item.ep)
        assert manifest["units"] == []
        assert store._current(db, item.aid, target)["active"] is False


@pytest.mark.asyncio
async def test_curator_restores_same_record_pending_without_new_attempt(planned):
    from tests.integration.persistence.test_chat_review_adapter import checkpoint_provider
    from src.models.sql.validation_history import ValidationFact
    from sqlalchemy import select
    item = planned
    context, ref, target = proposal(item)
    checkpoint = checkpoint_provider(item)
    with store.SessionLocal() as db:
        digest = selections.source_state_digest(db, item.aid)
    await item.adapter.select_source(context, checkpoint, operation_id="retire-for-restore",
        contribution_ref=ref, retirement_decision="approve", expected_source_sha=digest, reason="Outside task")
    with store.SessionLocal() as db:
        before = len(list(db.scalars(select(ValidationFact).where(ValidationFact.artifact_id == item.aid,
            ValidationFact.kind.in_(["attempt", "extraction_followup_request"])))))
        version = store._current(db, item.aid, target)["version"]
    curator = ReviewContext(item.scope, item.ep, item.scope.owner_id, actor_type="curator")
    arguments = dict(operation_id="curator-restore", restore_target_id=target,
                     expected_version=version, reason="Include for another review")
    result = await item.adapter.select_source(curator, checkpoint, **arguments)
    assert result["publication"]["ready"] is False
    current = checkpoint().envelope
    assert current.extracted_objects[0].metadata["validation_history"]["target_id"] == target
    assert current.metadata["record_counts"] == {"active": 1, "retired": 0, "pending": 1}
    assert await item.adapter.select_source(curator, checkpoint, **arguments) == result
    with store.SessionLocal() as db:
        assert store._current(db, item.aid, target)["active"] is True
        assert store._current(db, item.aid, target)["review"] == "pending"
        assert len(list(db.scalars(select(ValidationFact).where(ValidationFact.artifact_id == item.aid,
            ValidationFact.kind.in_(["attempt", "extraction_followup_request"]))))) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("opened_before,metadata_only", [(True, False), (False, False), (False, True)],
                         ids=["opened-row", "unopened-row", "metadata-only"])
async def test_workspace_history_survives_retirement_and_restore(planned, opened_before, metadata_only, monkeypatch):
    """metadata_only (v0.11.8): a record the pack gives no workspace row, such as an allele mention or
    evidence quote, is restored without one. v0.11.7 refused every such restore with
    "Restored record has no unique workspace projection"."""
    from datetime import datetime, timezone
    from uuid import UUID, uuid4
    from sqlalchemy import select
    from src.lib.curation_workspace.models import CurationReviewSession, CurationCandidate, DomainEnvelopeModel
    from src.lib.curation_workspace.record_retirement_service import listing, restore, detail
    from src.schemas.workspace_review import WorkspaceRecordRestoreRequest
    from src.schemas.curation_workspace import CurationCandidateSource
    from tests.integration.persistence.test_chat_review_adapter import checkpoint_provider
    item = planned
    from src.lib.domain_packs.materialization import DomainPackMetadataReviewRowMaterializer
    pack = item.pack
    if metadata_only:
        from dataclasses import replace as replace_pack
        definitions = [definition.model_copy(update={"metadata": {**definition.metadata, "object_role": "metadata_only"}})
                       if definition.object_type == "Annotation" else definition
                       for definition in pack.metadata.object_definitions]
        pack = replace_pack(pack, metadata=pack.metadata.model_copy(update={"object_definitions": definitions}))
        monkeypatch.setattr("src.lib.curation_workspace.adapter_registry.resolve_curation_domain_pack_by_id",
                            lambda _: pack)
    monkeypatch.setattr("src.lib.domain_packs.materialization._registered_materializer_for",
                        lambda _: DomainPackMetadataReviewRowMaterializer(pack.metadata))
    context, ref, target = proposal(item)
    base_checkpoint = checkpoint_provider(item)
    def checkpoint():
        from dataclasses import replace
        value = base_checkpoint()
        with store.SessionLocal() as db:
            row = db.get(DomainEnvelopeModel, item.plan.envelope.envelope_id)
            return replace(value, session_id=row.session_id if row is not None else None)
    # Materialize the initial checkpoint before attaching a workspace.
    from src.lib.domain_envelopes.persistence import write_domain_envelope_checkpoint
    initial_checkpoint = checkpoint()
    with store.SessionLocal.begin() as db:
        write_domain_envelope_checkpoint(db, initial_checkpoint)
    with store.SessionLocal.begin() as db:
        session = CurationReviewSession(adapter_key="fixture", document_id=UUID(item.scope.document_id),
            created_by_id=item.scope.owner_id, prepared_at=datetime.now(timezone.utc))
        db.add(session)
        db.flush()
        sid = session.id
        row = db.get(DomainEnvelopeModel, item.plan.envelope.envelope_id)
        if opened_before:
            row.session_id = sid
            db.add(CurationCandidate(session_id=sid, adapter_key="fixture", source=CurationCandidateSource.EXTRACTED,
                envelope_id=row.envelope_id, object_id="one", envelope_revision=row.revision))
        digest = selections.source_state_digest(db, item.aid)
    await item.adapter.select_source(context, checkpoint, operation_id="workspace-retire",
        contribution_ref=ref, retirement_decision="approve", expected_source_sha=digest, reason="Outside task")
    with store.SessionLocal.begin() as db:
        row = db.get(DomainEnvelopeModel, item.plan.envelope.envelope_id)
        row.session_id = sid
        db.flush()
        records = listing(db, sid)
        assert len(records) == 1
        record = records[0]
        page = detail(db, row.envelope_id, owner_id=item.scope.owner_id,
                      fact_id=record["proposal"]["fact_id"], sha256=record["proposal"]["sha256"], offset=0)
        assert 'propose_retirement' in page["content"]
        with pytest.raises(store.HistoryAccessError):
            detail(db, row.envelope_id, owner_id="other-owner", fact_id=record["proposal"]["fact_id"],
                   sha256=record["proposal"]["sha256"], offset=0)
        if opened_before:
            candidate = db.scalar(select(CurationCandidate).where(CurationCandidate.session_id == sid))
            assert candidate.candidate_metadata["record_retired"]
            from fastapi import HTTPException
            from src.lib.curation_workspace.session_mutation_service import decide_candidate
            from src.schemas.curation_workspace import CurationCandidateDecisionRequest
            with pytest.raises(HTTPException) as retired_error:
                decide_candidate(db, candidate.id,
                    CurationCandidateDecisionRequest(session_id=str(sid), candidate_id=str(candidate.id), action="accept"),
                    {"sub": item.scope.owner_id})
            assert retired_error.value.status_code == 409
            assert db.get(CurationReviewSession, sid).total_candidates == 0
    result = restore(item.plan.envelope.envelope_id, owner_id=item.scope.owner_id, groups=(),
        request=WorkspaceRecordRestoreRequest(request_id=uuid4(), target_id=UUID(target),
            expected_version=record["version"], reason="Curator requests inclusion"))
    assert not result["publication"]["ready"]
    with store.SessionLocal() as db:
        assert listing(db, sid) == []
        assert store._current(db, item.aid, target)["active"] is True
        candidate = db.scalar(select(CurationCandidate).where(CurationCandidate.session_id == sid))
        if metadata_only:
            assert candidate is None, "a record without a workspace row gets no candidate"
            assert db.get(CurationReviewSession, sid).total_candidates == 0
            return
        assert candidate.object_id == "one"
        assert not candidate.candidate_metadata.get("record_retired", False)
        assert db.get(CurationReviewSession, sid).total_candidates == 1


@pytest.mark.asyncio
async def test_restore_in_closed_episode_preserves_consumed_allowance(planned):
    from tests.integration.persistence.test_chat_review_adapter import checkpoint_provider
    from src.models.sql.validation_review import ValidationReviewEpisode
    item = planned
    context, ref, target = proposal(item)
    checkpoint = checkpoint_provider(item)
    with store.SessionLocal() as db:
        digest = selections.source_state_digest(db, item.aid)
    await item.adapter.select_source(context, checkpoint, operation_id="retire-closed",
        contribution_ref=ref, retirement_decision="approve", expected_source_sha=digest, reason="Outside task")
    with store.SessionLocal.begin() as db:
        episode = db.get(ValidationReviewEpisode, item.ep)
        episode.state = "complete"
        allowances = deepcopy(episode.allowances)
        version = store._current(db, item.aid, target)["version"]
    curator = ReviewContext(item.scope, item.ep, item.scope.owner_id, actor_type="curator")
    restored = await item.adapter.select_source(curator, checkpoint, operation_id="restore-closed",
        restore_target_id=target, expected_version=version, reason="Review again")
    assert not restored["publication"]["ready"]
    with store.SessionLocal() as db:
        assert db.get(ValidationReviewEpisode, item.ep).allowances == allowances
        assert db.get(ValidationReviewEpisode, item.ep).state == "complete"


@pytest.mark.parametrize("planned", ["three"], indirect=True)
def test_invalid_followup_sibling_does_not_discard_valid_entries(planned):
    from uuid import uuid4
    item = planned
    args = request_args(item)
    entries = {obj.metadata["validation_history"]["target_id"]: obj.model_dump(mode="json")
               for obj in item.plan.envelope.extracted_objects}
    with store.SessionLocal.begin() as db:
        op = uuid4().hex
        parent = store._append(db, item.aid, operation_id="decision:" + op, kind="decision",
            body={"actor": {"type": "agent", "id": "supervisor"}, "entries": [
                {"target_id": target, "action": "defer", "reason": "Investigate"} for target in entries]})
        store._append(db, item.aid, operation_id="episode-disposition:" + op,
            kind="episode_disposition", parent_id=item.ep, body={"selection_ids": []})
        args.update(parent_decision_id=parent.id, entry_ids=list(entries), current_entries=entries)
    context = ReviewContext(item.scope, item.ep, "supervisor")
    wid = extraction_scheduling.request(context, **args)
    claim = work.claim(item.scope, wid)
    assert claim is not None
    work.mark_submitted(item.scope, wid, claim["lease_token"])
    result = {"entries": [{"entry_id": target, "outcome": "no_new_information", "assessment": "No clarification",
        "remaining_uncertainty": "Unknown", "proposed_values": [], "evidence_record_ids": []} for target in entries]}
    result["entries"][1]["evidence_record_ids"] = ["unavailable-evidence"]
    retained = extraction_results.retain(item.scope, wid, claim["lease_token"], result, evidence_records=[])
    bodies = [store.read_fact(item.scope, item.aid, ref["fact_id"])["content"] for ref in retained["contributions"]]
    assert [body["selectable"] for body in bodies] == [True, False, True]
    assert bodies[1]["proposal"]["remaining_uncertainty"] == "Unknown"
    assert bodies[1]["proposal"]["evidence_record_ids"] == ["unavailable-evidence"]


def test_surviving_binding_missing_input_is_not_runnable_after_retirement(planned):
    from src.lib.validation_review import source_inputs, source_scheduling, admission
    from src.lib.validation_review.audit import append_fact
    item = planned
    context = ReviewContext(item.scope, item.ep, "supervisor")
    frozen = deepcopy(item.adapter.plan["initial_requests"][0])
    target = frozen["target_id"]
    with store.SessionLocal.begin() as db:
        decision = append_fact(db, item.aid, operation_id="retirement-input-test", kind="record_retirement_decision",
            body={"identity": {"decision": "approve"}})
        changed = source_inputs.update(db, item.aid, operation_id="missing-dependency", before={target: frozen},
            after={}, selection_id=decision.id)
        assert changed[0]["runnable"] is False
        assert not source_inputs.current(db, item.aid, frozen)
        decision_id = decision.id
    with pytest.raises(admission.ReviewStopped, match="required_inputs_unavailable"):
        source_scheduling.request(context, operation_id="try-missing-input", selection_id=decision_id,
            target_ids=[target], instructions="Assess surviving dependency", receipt={})


@pytest.mark.asyncio
async def test_all_retired_first_open_runs_real_workspace_pipeline(planned, monkeypatch):
    from uuid import UUID
    from src.lib.curation_workspace import pipeline
    from src.lib.curation_workspace.models import CurationExtractionResultRecord, DomainEnvelopeModel, CurationReviewSession
    from src.lib.curation_workspace.curation_prep_constants import CURATION_PREP_AGENT_ID
    from src.lib.curation_workspace.record_retirement_service import listing
    from src.lib.domain_packs.materialization import DomainPackMetadataReviewRowMaterializer
    from src.schemas.curation_workspace import CurationExtractionSourceKind
    from src.schemas.curation_prep import CurationPrepAgentOutput
    from tests.integration.persistence.test_chat_review_adapter import checkpoint_provider
    item = planned
    context, ref, _ = proposal(item)
    with store.SessionLocal() as db:
        digest = selections.source_state_digest(db, item.aid)
    with store.SessionLocal.begin() as db:
        source_record = CurationExtractionResultRecord(document_id=UUID(item.scope.document_id), adapter_key="fixture",
            agent_key="fixture_extractor", source_kind=CurationExtractionSourceKind.CHAT,
            user_id=item.scope.owner_id, candidate_count=1, payload_json=item.plan.envelope.model_dump(mode="json"))
        db.add(source_record)
        db.flush()
        source_id = source_record.id
    from dataclasses import replace
    base_checkpoint = checkpoint_provider(item)
    def checkpoint():
        return replace(base_checkpoint(), adapter_key="fixture", source_extraction_result_id=str(source_id))
    await item.adapter.select_source(context, checkpoint, operation_id="retire-before-prep",
        contribution_ref=ref, retirement_decision="approve", expected_source_sha=digest, reason="Outside task")
    monkeypatch.setattr(pipeline, "resolve_curation_domain_pack_by_id", lambda _: item.pack)
    monkeypatch.setattr(pipeline, "resolve_curation_domain_envelope_validator_by_id", lambda _: None)
    monkeypatch.setattr("src.lib.domain_packs.materialization._registered_materializer_for",
        lambda _: DomainPackMetadataReviewRowMaterializer(item.pack.metadata))
    with store.SessionLocal.begin() as db:
        row = db.get(DomainEnvelopeModel, item.plan.envelope.envelope_id)
        prep = CurationPrepAgentOutput.model_validate({"envelope_refs": [{
            "envelope_id": row.envelope_id, "envelope_revision": row.revision,
            "source_extraction_result_id": str(source_id),
            "domain_pack_id": item.pack.pack_id, "review_row_count": 0, "retired_record_count": 1}],
            "review_row_count": 0, "run_metadata": {"model_name": "deterministic_programmatic_mapper_v1",
                "token_usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}}})
        record = CurationExtractionResultRecord(document_id=UUID(item.scope.document_id), adapter_key="fixture",
            agent_key=CURATION_PREP_AGENT_ID, source_kind=CurationExtractionSourceKind.CHAT,
            user_id=item.scope.owner_id, candidate_count=0, payload_json=prep.model_dump(mode="json"),
            extraction_metadata={"final_run_metadata": prep.run_metadata.model_dump(mode="json")})
        db.add(record)
        db.flush()
        result = pipeline.execute_post_curation_pipeline(pipeline.PostCurationPipelineRequest(
            prep_output=prep, document_id=item.scope.document_id, source_kind=CurationExtractionSourceKind.CHAT,
            adapter_key="fixture", user_id=item.scope.owner_id, created_by_id=item.scope.owner_id,
            active_groups=(), prep_extraction_result_id=str(record.id)), db=db)
        session = db.get(CurationReviewSession, UUID(result.session_id))
        assert session.total_candidates == 0
        assert session.current_candidate_id is None
        assert len(listing(db, session.id)) == 1
        assert row.session_id == session.id


@pytest.mark.asyncio
@pytest.mark.parametrize("planned", ["three"], indirect=True)
async def test_restore_during_later_scoped_round_adds_pending_coverage(planned):
    from dataclasses import replace
    from uuid import uuid4
    from src.lib.validation_review import admission
    from src.lib.validation_review.validator_adapter import save_plan, ValidatorAdapter
    from tests.integration.persistence.test_chat_review_adapter import checkpoint_provider
    item = planned
    context, ref, target = proposal(item)
    checkpoint = checkpoint_provider(item)
    with store.SessionLocal() as db:
        digest = selections.source_state_digest(db, item.aid)
    await item.adapter.select_source(context, checkpoint, operation_id="retire-before-new-round",
        contribution_ref=ref, retirement_decision="approve", expected_source_sha=digest, reason="Outside task")
    with store.SessionLocal() as db:
        previous = selections.effective_episode(db, store._fact(db, item.aid, item.ep))
        version = store._current(db, item.aid, target)["version"]
    requested = previous["obligations"][0]["target_id"]
    ep = selections.start_episode(item.scope, item.aid, episode={"episode_id": str(uuid4()),
        "reason": "Explicit curator round for a surviving record", "obligations": previous["obligations"],
        "review_target_ids": [requested]})
    parent_scope = admission.create_scope(item.scope, operation_id=str(uuid4()), kind="workspace_operation", targets=1, episodes=1)
    sid = admission.create_scope(item.scope, operation_id=str(uuid4()), kind="document_run", targets=1, episodes=1, parent_id=parent_scope)
    admission.attach_episode(item.scope, artifact_id=item.aid, episode_id=ep, scope_id=sid,
        predecessor_id=item.ep, renewal_actor_id=item.scope.owner_id, renewal_reason="Curator requested another round", curator_round=True)
    envelope = checkpoint().envelope.model_copy(deep=True)
    envelope.metadata["review_episode_id"] = ep
    matches = tuple(match for match in item.plan.matches if match.object_envelope.pending_ref_id == "B")
    plan = replace(item.plan, envelope=envelope, matches=matches, initial_jobs=())
    adapter = ValidatorAdapter(item.scope, item.aid, ep, save_plan(plan, context=item.adapter.context), authenticated_groups=())
    curator = ReviewContext(item.scope, ep, item.scope.owner_id, actor_type="curator")
    restored = await adapter.select_source(curator, checkpoint, operation_id="restore-in-later-round",
        restore_target_id=target, expected_version=version, reason="Bring back for review")
    assert restored["publication"]["ready"] is False
    with store.SessionLocal() as db:
        manifest = selections.manifest_in_transaction(db, item.scope, item.aid, episode_id=ep)
        covered = selections.effective_episode(db, store._fact(db, item.aid, ep))["review_target_ids"]
        assert any(target in store._target_lineage(db, item.aid, unit) for unit in covered)
        assert any(target in store._target_lineage(db, item.aid, blocker["target_id"])
                   for blocker in manifest["blockers"] if blocker["target_id"])


@pytest.mark.parametrize("descendant", [False, True])
def test_curator_descendant_decision_blocks_whole_record_retirement(planned, descendant):
    item = planned
    context, ref, root = proposal(item)
    target = item.adapter.plan["initial_requests"][0]["target_id"] if descendant else root
    store.apply_decisions(item.scope, item.aid, operation_id="curator-child-review", actor={"type": "curator", "id": item.scope.owner_id},
        entries=[{"target_id": target, "expected_version": 0, "action": "defer", "reason": "Keep for curator assessment"}])
    with store.SessionLocal.begin() as db:
        with pytest.raises(store.HistoryConflict, match="Curator authority"):
            decide(db, item, context, ref, "approve")
        assert store._current(db, item.aid, root)["active"]


def test_reconsideration_of_missing_surviving_input_is_recoverable(planned):
    from src.lib.validation_review import scheduling, source_inputs, admission
    item = planned
    context = ReviewContext(item.scope, item.ep, "supervisor")
    frozen = deepcopy(item.adapter.plan["initial_requests"][0])
    target = frozen["target_id"]
    with store.SessionLocal.begin() as db:
        source_inputs.update(db, item.aid, operation_id="retirement-missing-input", before={target: frozen}, after={})
        ep, _ = admission.lock_episode(db, item.scope, item.ep)
        with pytest.raises(admission.ReviewStopped, match="required_inputs_unavailable"):
            scheduling._refresh_prerequisites(db, context, ep, {"input": frozen}, lambda *a: pytest.fail("No refresh when input absent"))


@pytest.mark.asyncio
async def test_old_publication_without_record_counts_remains_finalizable(planned, monkeypatch):
    from src.lib.validation_history import projection
    from tests.integration.persistence.test_chat_review_adapter import checkpoint_provider, entries_for
    from src.lib.validation_review import decisions
    from src.schemas.domain_envelope import DomainEnvelope
    item = planned
    from tests.unit.lib.domain_packs.test_validator_dispatch import _result_payload
    monkeypatch.setattr("src.lib.validation_review.validator_adapter._default_package_scoped_validator_runner",
        lambda: lambda request, binding, **kw: {**_result_payload(request, resolved_values={"curie": "ECO:correct"}), "resolved_objects": []})
    monkeypatch.setattr("src.lib.validation_review.validator_adapter._default_package_scoped_validator_batch_runner",
        lambda: lambda *a, **k: pytest.fail("Unexpected batch"))
    await item.adapter.initial()
    decisions.record_decisions(ReviewContext(item.scope, item.ep, "supervisor"),
        checkpoint_request=checkpoint_provider(item)(), operation_id="accept-for-old-publication", entries=entries_for(item, "accept"))
    with store.SessionLocal.begin() as db:
        manifest = selections.manifest_in_transaction(db, item.scope, item.aid, episode_id=item.ep)
        assert "record_counts" not in manifest
        envelope = checkpoint_provider(item)().envelope.model_copy(deep=True)
        envelope.metadata.pop("record_counts", None)
        old = store._append(db, item.aid, operation_id="historical-publication-shape", kind="selected_projection", body={
            "manifest": manifest, "envelope_revision": 1, "projection": envelope.model_dump(mode="json")})
        ref = {"artifact_id": item.aid, "fact_id": old.id, "body_sha256": old.body_sha,
               "manifest_sha256": manifest["sha256"], "episode_id": item.ep, "envelope_revision": 1}
    read, verified = projection.read_published_projection(item.scope, ref, finalized=True)
    assert isinstance(read, DomainEnvelope)
    assert verified == manifest
    assert "record_counts" not in read.metadata

    # Continue this artifact from its inline fact, then replay an earlier delta write.
    from src.models.sql.validation_history import ValidationBody
    with store.SessionLocal.begin() as db:
        def publish(operation, revision):
            return projection.pin_publication_in_transaction(
                db, item.scope, item.aid, operation_id=operation, manifest=manifest,
                envelope=read, envelope_revision=revision,
            ).metadata["selected_projection"]

        first = publish("after-inline", 2)
        pointer = db.get(ValidationBody, first["body_sha256"]).content
        assert "projection" not in pointer
        assert db.get(ValidationBody, pointer["checkpoint_sha256"]).content["parent_sha256"] == ref["body_sha256"]
        publish("subsequent", 3)
        assert publish("after-inline", 2) == first
        with pytest.raises(store.HistoryConflict, match="different immutable content"):
            publish("after-inline", 4)
    exact, _ = projection.read_published_projection(item.scope, first, finalized=True)
    assert exact.extracted_objects == read.extracted_objects
    assert projection.read_published_projection(item.scope, ref, finalized=True)[0] == read

    # Review packet references page both generations after later saves.
    import json
    from src.lib.validation_review import reads
    for reference in (ref, first):
        chunks = []
        offset = 0
        while offset is not None:
            page = reads.read(item.scope, item.ep, fact_id=reference["fact_id"],
                              sha256=reference["body_sha256"], offset=offset)
            assert page["sha256"] == reference["body_sha256"]
            chunks.append(page["content"])
            offset = page["next_offset"]
        detail = json.loads("".join(chunks))
        assert detail["envelope_revision"] == reference["envelope_revision"]
        assert detail["manifest"] == manifest
        assert detail["projection"]["extracted_objects"] == envelope.model_dump(mode="json")["extracted_objects"]


@pytest.mark.asyncio
@pytest.mark.parametrize("planned", ["three"], indirect=True)
async def test_retirement_changed_surviving_input_reaches_validator_with_history(planned, monkeypatch):
    from tests.integration.persistence.test_chat_review_adapter import checkpoint_provider
    from tests.unit.lib.domain_packs.test_validator_dispatch import _result_payload
    from src.lib.validation_review import source_inputs
    from src.lib.validation_review.validator_adapter import RECONSIDERATION_INPUT
    item = planned
    context, ref, root = proposal(item)
    with store.SessionLocal() as db:
        digest = selections.source_state_digest(db, item.aid)
    result = await item.adapter.select_source(context, checkpoint_provider(item), operation_id="retire-for-dependency",
        contribution_ref=ref, retirement_decision="approve", expected_source_sha=digest, reason="Outside task")
    frozen = deepcopy(item.adapter.plan["initial_requests"][1])
    target = frozen["target_id"]
    before = deepcopy(frozen)
    frozen["request"]["selected_inputs"]["curie"] = "eco:new-context"
    with store.SessionLocal.begin() as db:
        source_inputs.update(db, item.aid, operation_id="retirement-dependent-input", before={target: before},
            after={target: frozen}, selection_id=result["decision_id"])
    contexts = []
    def run(request, binding, **kwargs):
        contexts.append(RECONSIDERATION_INPUT.get())
        return {**_result_payload(request, resolved_values={"curie": "ECO:correct"}), "resolved_objects": []}
    monkeypatch.setattr("src.lib.validation_review.validator_adapter._default_package_scoped_validator_runner", lambda: run)
    monkeypatch.setattr("src.lib.validation_review.validator_adapter._default_package_scoped_validator_batch_runner", lambda: lambda *a, **k: pytest.fail("Unexpected batch"))
    outcome = await item.adapter.assess_source(context, operation_id="assess-retirement-dependency",
        selection_id=result["decision_id"], target_ids=[target], instructions="Recheck using changed context")
    assert outcome["state"] == "completed"
    assert contexts[0]["context"]["specialist_context"]["supervisor_request"]["instructions"] == "Recheck using changed context"


@pytest.mark.asyncio
async def test_historical_validator_generated_objects_do_not_inflate_retirement_counts(planned):
    from tests.integration.persistence.test_chat_review_adapter import checkpoint_provider
    from src.lib.validation_history.record_lifecycle import counts
    item = planned
    context, ref, _ = proposal(item)
    with store.SessionLocal.begin() as db:
        store._append(db, item.aid, operation_id="old-derived-object", kind="target", body={
            "object_ref": "historical-derived", "payload": {"value": "old"},
            "origin": {"kind": "validator_contribution", "completion_id": "historical-completion"}})
        assert counts(db, item.aid, [])["active"] == 1
        digest = selections.source_state_digest(db, item.aid)
    result = await item.adapter.select_source(context, checkpoint_provider(item), operation_id="retire-last-original",
        contribution_ref=ref, retirement_decision="approve", expected_source_sha=digest, reason="Outside task")
    assert result["publication"]["ready"]
    assert checkpoint_provider(item)().envelope.metadata["record_counts"] == {"active": 0, "retired": 1, "pending": 0}


@pytest.mark.asyncio
async def test_curator_acceptance_serializes_before_concurrent_retirement(planned):
    from concurrent.futures import ThreadPoolExecutor, TimeoutError
    from uuid import UUID
    from datetime import datetime, timezone
    from src.lib.curation_workspace.models import CurationReviewSession, CurationCandidate, DomainEnvelopeModel, CurationDraft
    from src.lib.curation_workspace.session_mutation_service import decide_candidate
    from src.lib.domain_envelopes.persistence import write_domain_envelope_checkpoint
    from src.schemas.curation_workspace import CurationCandidateDecisionRequest, CurationCandidateSource
    from tests.integration.persistence.test_chat_review_adapter import checkpoint_provider
    item = planned
    context, ref, target = proposal(item)
    checkpoint = checkpoint_provider(item)
    with store.SessionLocal.begin() as db:
        write_domain_envelope_checkpoint(db, checkpoint())
        session = CurationReviewSession(adapter_key="fixture", document_id=UUID(item.scope.document_id), created_by_id=item.scope.owner_id, prepared_at=datetime.now(timezone.utc))
        db.add(session)
        db.flush()
        row = db.get(DomainEnvelopeModel, item.plan.envelope.envelope_id)
        row.session_id = session.id
        candidate = CurationCandidate(session_id=session.id, adapter_key="fixture", source=CurationCandidateSource.EXTRACTED,
            envelope_id=row.envelope_id, object_id="one", envelope_revision=row.revision)
        db.add(candidate)
        db.flush()
        db.add(CurationDraft(candidate_id=candidate.id, adapter_key="fixture", fields=[]))
        db.flush()
        sid, cid = session.id, candidate.id
        digest = selections.source_state_digest(db, item.aid)
    arguments = dict(operation_id="racing-retirement", contribution_ref=ref,
        retirement_decision="approve", expected_source_sha=digest, reason="Outside task")
    with ThreadPoolExecutor(max_workers=1) as executor:
        with store.SessionLocal.begin() as db:
            decide_candidate(db, cid, CurationCandidateDecisionRequest(session_id=str(sid), candidate_id=str(cid),
                action="accept", advance_queue=False), {"sub": item.scope.owner_id})
            future = executor.submit(item.adapter._select_source, context, checkpoint, arguments)
            with pytest.raises(TimeoutError):
                future.result(timeout=0.1)  # Curator transaction still owns the shared artifact lock.
        with pytest.raises(store.HistoryConflict, match="Curator row decision"):
            future.result(timeout=10)
    with store.SessionLocal() as db:
        assert store._current(db, item.aid, target)["active"]


@pytest.mark.asyncio
@pytest.mark.parametrize("planned", ["three"], indirect=True)
async def test_decision_recounts_sibling_retired_before_the_artifact_lock(planned, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from datetime import datetime, timezone
    from uuid import UUID
    from src.lib.curation_workspace import session_mutation_service as service
    from src.lib.curation_workspace.models import CurationReviewSession, CurationCandidate, CurationDraft, DomainEnvelopeModel
    from src.lib.curation_workspace.session_mutation_service import decide_candidate
    from src.lib.domain_envelopes.persistence import write_domain_envelope_checkpoint
    from src.lib.domain_packs.materialization import DomainPackMetadataReviewRowMaterializer
    from src.schemas.curation_workspace import CurationCandidateDecisionRequest, CurationCandidateSource
    from tests.integration.persistence.test_chat_review_adapter import checkpoint_provider
    item = planned
    context, ref, _ = proposal(item)
    checkpoint = checkpoint_provider(item)
    monkeypatch.setattr("src.lib.domain_packs.materialization._registered_materializer_for",
        lambda _: DomainPackMetadataReviewRowMaterializer(item.pack.metadata))
    with store.SessionLocal.begin() as db:
        write_domain_envelope_checkpoint(db, checkpoint())
        session = CurationReviewSession(adapter_key="fixture", document_id=UUID(item.scope.document_id),
            created_by_id=item.scope.owner_id, prepared_at=datetime.now(timezone.utc))
        db.add(session)
        db.flush()
        row = db.get(DomainEnvelopeModel, item.plan.envelope.envelope_id)
        row.session_id = session.id
        ids = []
        for order, name in enumerate("AB"):
            candidate = CurationCandidate(session_id=session.id, adapter_key="fixture", source=CurationCandidateSource.EXTRACTED,
                envelope_id=row.envelope_id, object_id=name, order=order, envelope_revision=row.revision)
            db.add(candidate)
            db.flush()
            db.add(CurationDraft(candidate_id=candidate.id, adapter_key="fixture", fields=[]))
            ids.append(candidate.id)
        sid = session.id
        digest = selections.source_state_digest(db, item.aid)
    from dataclasses import replace
    original_checkpoint = checkpoint
    def checkpoint():
        return replace(original_checkpoint(), session_id=sid)
    loaded, retired = Event(), Event()
    original_lock = service.lock_projection_artifact
    def lock(db, artifact_id):
        loaded.set()
        assert retired.wait(10)
        return original_lock(db, artifact_id)
    monkeypatch.setattr(service, "lock_projection_artifact", lock)
    def accept_sibling():
        with store.SessionLocal.begin() as db:
            decide_candidate(db, ids[1], CurationCandidateDecisionRequest(session_id=str(sid), candidate_id=str(ids[1]),
                action="accept", advance_queue=True), {"sub": item.scope.owner_id})
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(accept_sibling)
        try:
            assert loaded.wait(10)
            await item.adapter.select_source(context, checkpoint, operation_id="retire-loaded-sibling",
                contribution_ref=ref, retirement_decision="approve", expected_source_sha=digest, reason="Outside task")
        finally:
            retired.set()
        future.result(timeout=10)
    with store.SessionLocal() as db:
        session = db.get(CurationReviewSession, sid)
        assert session.total_candidates == 1
        assert session.pending_candidates == 0
        assert session.current_candidate_id != ids[0]


def test_an_extractor_recommendation_cannot_retire_a_record_the_curator_asked_to_re_review(planned):
    """The curator decides the records of a curator-requested round on every retirement path (ALL-1502)."""
    from uuid import uuid4
    from src.lib.validation_review import admission
    from src.lib.validation_review.record_retirement import CURATOR_ROUND_REFUSAL
    item = planned
    _, ref, root = proposal(item)
    with store.SessionLocal() as db:
        previous = selections.effective_episode(db, store._fact(db, item.aid, item.ep))
    requested = previous["obligations"][0]["target_id"]
    ep = selections.start_episode(item.scope, item.aid, episode={"episode_id": str(uuid4()),
        "reason": "Curator round for this record", "obligations": previous["obligations"],
        "review_target_ids": [requested]})
    parent = admission.create_scope(item.scope, operation_id=str(uuid4()), kind="workspace_operation", targets=1, episodes=1)
    sid = admission.create_scope(item.scope, operation_id=str(uuid4()), kind="document_run", targets=1, episodes=1, parent_id=parent)
    admission.attach_episode(item.scope, artifact_id=item.aid, episode_id=ep, scope_id=sid, predecessor_id=item.ep,
        renewal_actor_id=item.scope.owner_id, renewal_reason="Curator asked again", curator_round=True)
    context = ReviewContext(item.scope, ep, "supervisor")
    with store.SessionLocal.begin() as db:
        with pytest.raises(store.HistoryConflict) as refused:
            decide(db, item, context, ref, "approve", operation_id="approve-in-curator-round",
                   publish=lambda *args: pytest.fail("nothing is published"))
        assert str(refused.value) == CURATOR_ROUND_REFUSAL
        assert store._current(db, item.aid, root)["active"]
    with store.SessionLocal.begin() as db:
        declined = decide(db, item, context, ref, "decline", operation_id="decline-in-curator-round")
        assert declined["retired"] is False, "declining changes nothing, so it stays available"


@pytest.mark.asyncio
@pytest.mark.parametrize("planned", ["three"], indirect=True)
async def test_curator_retires_pending_record_unblocking_export_and_prep_then_restores(planned, monkeypatch):
    """Curator can remove a pending record before curation prep, unblocking remaining accepted records, and restore it."""
    from dataclasses import replace
    from uuid import UUID, uuid4
    from sqlalchemy import select
    from src.lib.curation_workspace import pipeline
    from src.lib.curation_workspace.curation_prep_constants import CURATION_PREP_AGENT_ID
    from src.lib.curation_workspace.models import (
        CurationCandidate, CurationExtractionResultRecord, CurationReviewSession, DomainEnvelopeModel,
    )
    from src.lib.curation_workspace.record_retirement_service import listing, restore, retire, retirable_listing
    from src.lib.curation_workspace.review_history_service import history_page
    from src.lib.domain_envelopes.persistence import write_domain_envelope_checkpoint
    from src.lib.domain_packs.materialization import DomainPackMetadataReviewRowMaterializer
    from src.lib.validation_history import projection
    from src.lib.validation_history.record_lifecycle import retired_records
    from src.lib.validation_review import decisions
    from src.lib.validation_review.record_retirement import retired_in_review
    from src.schemas.curation_prep import CurationPrepAgentOutput
    from src.schemas.curation_workspace import CurationExtractionSourceKind
    from src.schemas.workspace_review import WorkspaceRecordRestoreRequest, WorkspaceRecordRetireRequest
    from tests.integration.persistence.test_chat_review_adapter import checkpoint_provider, entries_for
    from tests.unit.lib.domain_packs.test_validator_dispatch import _result_payload

    item = planned
    monkeypatch.setattr("src.lib.validation_review.validator_adapter._default_package_scoped_validator_runner",
        lambda: lambda request, binding, **kw: {**_result_payload(request, resolved_values={"curie": "ECO:correct"}), "resolved_objects": []})
    monkeypatch.setattr("src.lib.validation_review.validator_adapter._default_package_scoped_validator_batch_runner",
        lambda: lambda *a, **k: pytest.fail("Unexpected batch"))
    monkeypatch.setattr(pipeline, "resolve_curation_domain_pack_by_id", lambda _: item.pack)
    monkeypatch.setattr(pipeline, "resolve_curation_domain_envelope_validator_by_id", lambda _: None)
    monkeypatch.setattr("src.lib.domain_packs.materialization._registered_materializer_for",
        lambda _: DomainPackMetadataReviewRowMaterializer(item.pack.metadata))

    await item.adapter.initial()
    targets = [obj.metadata["validation_history"]["target_id"] for obj in item.plan.envelope.extracted_objects]
    pending_root = targets[2]

    with store.SessionLocal.begin() as db:
        source_record = CurationExtractionResultRecord(
            document_id=UUID(item.scope.document_id), adapter_key="fixture",
            agent_key="fixture_extractor", source_kind=CurationExtractionSourceKind.CHAT,
            user_id=item.scope.owner_id, candidate_count=3,
            payload_json=item.plan.envelope.model_dump(mode="json"))
        db.add(source_record)
        db.flush()
        source_id = source_record.id

    base_checkpoint = checkpoint_provider(item)
    initial = replace(base_checkpoint(), adapter_key="fixture", source_extraction_result_id=str(source_id))
    with store.SessionLocal.begin() as db:
        write_domain_envelope_checkpoint(db, initial)

    # Accept the first two records and leave the third record pending.
    all_entries = entries_for(item, "accept")
    with store.SessionLocal() as db:
        keep_entries = [
            entry for entry in all_entries
            if pending_root not in store._target_lineage(db, item.aid, entry["decision_unit_id"])
        ]
    decisions.record_decisions(
        ReviewContext(item.scope, item.ep, "supervisor"),
        checkpoint_request=replace(base_checkpoint(), adapter_key="fixture", source_extraction_result_id=str(source_id)),
        operation_id="accept-two-leave-third-pending",
        entries=keep_entries,
    )

    pub_before = projection.latest_publication_reference(item.scope, item.aid)
    with pytest.raises(store.SelectionNotReady):
        projection.read_published_projection(item.scope, pub_before, finalized=True)

    # Non-owner is refused before curation prep.
    with pytest.raises(store.HistoryAccessError):
        retire(item.plan.envelope.envelope_id, owner_id="other-curator", groups=(),
               request=WorkspaceRecordRetireRequest(request_id=uuid4(), target_id=UUID(pending_root),
                                                    expected_version=0, reason="Not mine"))

    # Owner removes the pending record before curation prep with a reason.
    retire_request = WorkspaceRecordRetireRequest(
        request_id=uuid4(), target_id=UUID(pending_root), expected_version=0,
        reason="Background allele mentioned in discussion, not from this study")
    retired_result = retire(item.plan.envelope.envelope_id, owner_id=item.scope.owner_id,
                            groups=(), request=retire_request)
    assert retired_result["retired"] is True
    assert retired_result["decision"] == "retire"
    assert retired_result["publication"]["ready"] is True

    # Exact replay with the same request_id is idempotent; changed identity conflicts.
    assert retire(item.plan.envelope.envelope_id, owner_id=item.scope.owner_id,
                  groups=(), request=retire_request) == retired_result
    with pytest.raises(store.HistoryConflict, match="identity conflict"):
        retire(item.plan.envelope.envelope_id, owner_id=item.scope.owner_id, groups=(),
               request=WorkspaceRecordRetireRequest(
                   request_id=retire_request.request_id, target_id=UUID(pending_root),
                   expected_version=0, reason="Different reason with same request id"))

    # Finalized export read is now unblocked with the remaining 2 accepted records.
    pub_after = projection.latest_publication_reference(item.scope, item.aid)
    finalized_envelope, finalized_manifest = projection.read_published_projection(
        item.scope, pub_after, finalized=True)
    assert finalized_manifest["ready"] is True
    assert [obj.metadata["validation_history"]["target_id"] for obj in finalized_envelope.extracted_objects] == targets[:2]
    assert finalized_envelope.metadata["record_counts"] == {"active": 2, "retired": 1, "pending": 0}

    with store.SessionLocal() as db:
        retired_list = retired_records(db, item.aid)
        assert len(retired_list) == 1
        assert retired_list[0]["target_id"] == pending_root
        assert retired_list[0]["retired_by"] == "curator"
        assert retired_list[0]["actor"] == {"type": "curator", "id": item.scope.owner_id}
        assert retired_list[0]["reason"] == retire_request.reason
        assert retired_list[0]["proposal"] is None
        assert retired_in_review(db, item.aid, item.ep) == []

    # Curation prep succeeds for the remaining 2 accepted records and keeps retired history visible.
    with store.SessionLocal.begin() as db:
        row = db.get(DomainEnvelopeModel, item.plan.envelope.envelope_id)
        prep = CurationPrepAgentOutput.model_validate({"envelope_refs": [{
            "envelope_id": row.envelope_id, "envelope_revision": row.revision,
            "source_extraction_result_id": str(source_id),
            "domain_pack_id": item.pack.pack_id, "review_row_count": 2, "retired_record_count": 1}],
            "review_row_count": 2, "run_metadata": {"model_name": "deterministic_programmatic_mapper_v1",
                "token_usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}}})
        prep_record = CurationExtractionResultRecord(
            document_id=UUID(item.scope.document_id), adapter_key="fixture",
            agent_key=CURATION_PREP_AGENT_ID, source_kind=CurationExtractionSourceKind.CHAT,
            user_id=item.scope.owner_id, candidate_count=2, payload_json=prep.model_dump(mode="json"),
            extraction_metadata={"final_run_metadata": prep.run_metadata.model_dump(mode="json")})
        db.add(prep_record)
        db.flush()
        prep_result = pipeline.execute_post_curation_pipeline(pipeline.PostCurationPipelineRequest(
            prep_output=prep, document_id=item.scope.document_id, source_kind=CurationExtractionSourceKind.CHAT,
            adapter_key="fixture", user_id=item.scope.owner_id, created_by_id=item.scope.owner_id,
            active_groups=(), prep_extraction_result_id=str(prep_record.id)), db=db)
        session = db.get(CurationReviewSession, UUID(prep_result.session_id))
        sid = session.id
        assert session.total_candidates == 2
        session_retired = listing(db, sid)
        assert len(session_retired) == 1
        assert session_retired[0]["retired_by"] == "curator"
        assert session_retired[0]["reason"] == retire_request.reason
        session_retirable = retirable_listing(db, sid)
        assert {entry["target_id"] for entry in session_retirable} == set(targets[:2])
        retired_version = session_retired[0]["version"]

    # Restoring the curator-retired record brings it back for review and preserves both reasons in history.
    restore_reason = "Restored to double-check construct details in supplemental table"
    restored = restore(
        item.plan.envelope.envelope_id, owner_id=item.scope.owner_id, groups=(),
        request=WorkspaceRecordRestoreRequest(
            request_id=uuid4(), target_id=UUID(pending_root),
            expected_version=retired_version, reason=restore_reason))
    assert restored["publication"]["ready"] is False
    with store.SessionLocal() as db:
        assert listing(db, sid) == []
        assert {entry["target_id"] for entry in retirable_listing(db, sid)} == set(targets)
        assert store._current(db, item.aid, pending_root)["active"] is True
        assert store._current(db, item.aid, pending_root)["review"] == "pending"
        restored_candidate = db.scalar(select(CurationCandidate).where(
            CurationCandidate.session_id == sid,
            CurationCandidate.object_id == item.plan.envelope.extracted_objects[2].pending_ref_id))
        assert restored_candidate is not None
        entries = []
        after = 0
        while after is not None:
            page = history_page(db, restored_candidate.id, owner_id=item.scope.owner_id, after=after)
            entries.extend(page["entries"])
            after = page["next_after"]
        kinds_and_reasons = [(entry["kind"], entry["actor"], entry["reason"]) for entry in entries
                             if entry["kind"] in {"record_retirement_decision", "record_restoration"}]
        assert kinds_and_reasons == [
            ("record_retirement_decision", {"type": "curator", "id": item.scope.owner_id}, retire_request.reason),
            ("record_restoration", {"type": "curator", "id": item.scope.owner_id}, restore_reason),
        ]


@pytest.mark.asyncio
async def test_curator_retire_works_with_curator_authority_and_closed_round_and_rejects_stale_version(planned):
    """Curator authority does not block the curator, closed episodes allow removal, and version CAS is enforced."""
    from datetime import datetime, timezone
    from uuid import UUID, uuid4
    from src.lib.curation_workspace.models import CurationCandidate, CurationReviewSession, DomainEnvelopeModel
    from src.lib.curation_workspace.record_retirement_service import retire
    from src.lib.domain_envelopes.persistence import write_domain_envelope_checkpoint
    from src.models.sql.validation_review import ValidationReviewEpisode
    from src.schemas.curation_workspace import CurationCandidateSource, CurationCandidateStatus
    from src.schemas.workspace_review import WorkspaceRecordRetireRequest
    from tests.integration.persistence.test_chat_review_adapter import checkpoint_provider

    item = planned
    target = item.plan.envelope.extracted_objects[0].metadata["validation_history"]["target_id"]
    checkpoint = checkpoint_provider(item)
    with store.SessionLocal.begin() as db:
        write_domain_envelope_checkpoint(db, checkpoint())
        session = CurationReviewSession(
            adapter_key="fixture", document_id=UUID(item.scope.document_id),
            created_by_id=item.scope.owner_id, prepared_at=datetime.now(timezone.utc))
        db.add(session)
        db.flush()
        row = db.get(DomainEnvelopeModel, item.plan.envelope.envelope_id)
        row.session_id = session.id
        db.add(CurationCandidate(
            session_id=session.id, adapter_key="fixture", source=CurationCandidateSource.EXTRACTED,
            status=CurationCandidateStatus.ACCEPTED, envelope_id=row.envelope_id,
            object_id="one", envelope_revision=row.revision))
        db.get(ValidationReviewEpisode, item.ep).state = "complete"

    # Curator defer on target (would block supervisor retirement) plus accepted row status.
    store.apply_decisions(
        item.scope, item.aid, operation_id="curator-defer-before-remove",
        actor={"type": "curator", "id": item.scope.owner_id},
        entries=[{"target_id": target, "expected_version": 0, "action": "defer", "reason": "Checking"}])

    # Stale expected_version (0 instead of 1) is rejected.
    with pytest.raises(store.HistoryConflict, match="Record version changed"):
        retire(item.plan.envelope.envelope_id, owner_id=item.scope.owner_id, groups=(),
               request=WorkspaceRecordRetireRequest(
                   request_id=uuid4(), target_id=UUID(target), expected_version=0, reason="Remove duplicate"))

    # Current expected_version (1) succeeds even with curator authority and closed round.
    result = retire(item.plan.envelope.envelope_id, owner_id=item.scope.owner_id, groups=(),
                    request=WorkspaceRecordRetireRequest(
                        request_id=uuid4(), target_id=UUID(target), expected_version=1, reason="Duplicate mention"))
    assert result["retired"] is True
    assert result["publication"]["ready"] is True
    with store.SessionLocal() as db:
        assert store._current(db, item.aid, target)["active"] is False
        assert db.get(ValidationReviewEpisode, item.ep).state == "complete"

    # Retiring an already-retired record is refused cleanly.
    with pytest.raises(store.HistoryConflict, match="This record is already removed from the results"):
        retire(item.plan.envelope.envelope_id, owner_id=item.scope.owner_id, groups=(),
               request=WorkspaceRecordRetireRequest(
                   request_id=uuid4(), target_id=UUID(target), expected_version=2, reason="Try again"))


def test_curator_retire_excludes_curator_authored_artifacts_but_allows_curator_edited_extracted_records(
    planned, scope, monkeypatch,
):
    """Manual curator_authored artifacts are excluded from retirement; curator-edited extracted records remain retirable."""
    from datetime import datetime, timezone
    from uuid import UUID, uuid4
    from src.lib.curation_workspace.models import CurationReviewSession, DomainEnvelopeModel
    from src.lib.curation_workspace.record_retirement_service import retirable_listing, retire
    from src.lib.domain_envelopes.persistence import DomainEnvelopeCheckpointRequest, write_domain_envelope_checkpoint
    from src.lib.domain_packs.validator_dispatch import ValidatorRuntimeContext, prepare_validator_dispatch
    from src.lib.validation_history import runtime
    from src.lib.validation_review import admission
    from src.lib.validation_review.validator_adapter import save_plan
    from src.schemas.domain_envelope import CuratableObjectEnvelope, DomainEnvelope
    from src.schemas.workspace_review import WorkspaceRecordRetireRequest
    from tests.integration.persistence.test_chat_review_adapter import checkpoint_provider

    item = planned
    extracted_target = item.plan.envelope.extracted_objects[0].metadata["validation_history"]["target_id"]
    monkeypatch.setattr("src.lib.curation_workspace.adapter_registry.resolve_curation_domain_pack_by_id",
                        lambda _: item.pack)

    # Build a manual curator_authored envelope with a saved review plan in the same session.
    manual_envelope = DomainEnvelope(
        envelope_id=uuid4().hex, domain_pack_id=item.pack.pack_id,
        extracted_objects=[CuratableObjectEnvelope(
            object_type="Annotation", pending_ref_id="manual-1",
            payload={"term": "manual", "curie": "ECO:1", "note": "curator added"})],
    )
    manual_envelope = runtime.capture_extraction(
        scope=item.scope, producer_id="manual:" + uuid4().hex,
        envelope=manual_envelope, typed=manual_envelope.model_dump(mode="json"),
        provenance={"source": "curator_manual"}, subject_kind="curator_authored",
    )
    runtime_context = ValidatorRuntimeContext(
        user_id=item.scope.owner_id, document_id=item.scope.document_id, authenticated_groups=())
    manual_plan = prepare_validator_dispatch(manual_envelope, item.pack, runtime_context=runtime_context)
    save_plan(manual_plan, context=runtime_context)
    manual_aid = manual_plan.history_binding.artifact_id
    manual_ep = manual_plan.envelope.metadata["review_episode_id"]
    manual_sid = admission.create_scope(item.scope, operation_id=uuid4().hex, kind="document_run", targets=1, episodes=1)
    admission.attach_episode(item.scope, artifact_id=manual_aid, episode_id=manual_ep, scope_id=manual_sid)
    manual_target = manual_plan.envelope.extracted_objects[0].metadata["validation_history"]["target_id"]

    with store.SessionLocal.begin() as db:
        session = CurationReviewSession(
            adapter_key="fixture", document_id=UUID(item.scope.document_id),
            created_by_id=item.scope.owner_id, prepared_at=datetime.now(timezone.utc))
        db.add(session)
        db.flush()
        sid = session.id
        write_domain_envelope_checkpoint(db, checkpoint_provider(item)())
        db.get(DomainEnvelopeModel, item.plan.envelope.envelope_id).session_id = sid
        write_domain_envelope_checkpoint(db, DomainEnvelopeCheckpointRequest(
            project_key="fixture", envelope=manual_plan.envelope, expected_revision=0,
            document_id=item.scope.document_id, session_id=sid, adapter_key="fixture"))
        # Record a real curator_value overlay edit on the extracted record (still subject_kind="extracted").
        from src.lib.validation_history import curator_authority
        curator_authority.record_patch(
            db, item.scope, item.aid, event_id="curator-edit-extracted", actor_id=item.scope.owner_id,
            body={
                "target_id": extracted_target, "object_id": "one", "action": "edit", "atomic": False,
                "changes": [{"target_id": extracted_target, "path": "note",
                             "anchor": {"target_id": extracted_target, "suffix": ["note"]},
                             "present": True, "value": "edited by curator"}],
            },
        )

    with store.SessionLocal() as db:
        listed = retirable_listing(db, sid)
        assert [entry["target_id"] for entry in listed] == [extracted_target]

    # Manual curator_authored record is refused by retire().
    with pytest.raises(store.HistoryConflict, match="Manually added records cannot be removed with this action"):
        retire(manual_plan.envelope.envelope_id, owner_id=item.scope.owner_id, groups=(),
               request=WorkspaceRecordRetireRequest(
                   request_id=uuid4(), target_id=UUID(manual_target), expected_version=0, reason="Try removing manual"))

    # Curator-edited extracted record remains retirable.
    retired = retire(item.plan.envelope.envelope_id, owner_id=item.scope.owner_id, groups=(),
                     request=WorkspaceRecordRetireRequest(
                         request_id=uuid4(), target_id=UUID(extracted_target), expected_version=0,
                         reason="Edited extracted record is out of scope"))
    assert retired["retired"] is True


@pytest.mark.parametrize("referrer_count,expected_message", [
    (1, 'Record "Ref One" still refers to this record; remove that record first, or keep this record'),
    (2, 'Records "Ref One" and "Ref Two" still refer to this record; remove those records first, or keep this record'),
])
def test_curator_retire_refuses_removing_referenced_record_with_plain_wording(
    planned, monkeypatch, referrer_count, expected_message,
):
    """Curator refusal message is plain and handles singular and plural referring records."""
    from src.lib.validation_history.projection import without_records
    from src.lib.validation_review import record_retirement
    from src.schemas.domain_envelope import CuratableObjectEnvelope, DomainEnvelope, ObjectRef

    target_obj = CuratableObjectEnvelope(
        object_type="Annotation", pending_ref_id="target-ref",
        payload={"term": "Base"}, metadata={"validation_history": {"target_id": "t-target"}})
    referrers = [
        CuratableObjectEnvelope(
            object_type="Annotation", pending_ref_id="ref-1",
            payload={"term": "Ref One"}, object_refs=[ObjectRef(pending_ref_id="target-ref")],
            metadata={"validation_history": {"target_id": "t-ref-1"}}),
        CuratableObjectEnvelope(
            object_type="Annotation", pending_ref_id="ref-2",
            payload={"term": "Ref Two"}, object_refs=[ObjectRef(pending_ref_id="target-ref")],
            metadata={"validation_history": {"target_id": "t-ref-2"}}),
    ][:referrer_count]
    source = DomainEnvelope(
        envelope_id="env-refs", domain_pack_id=planned.pack.pack_id,
        extracted_objects=[target_obj, *referrers])
    updated = without_records(source.model_copy(deep=True), {"t-target"})
    monkeypatch.setattr(record_retirement, "_record_label", lambda _pack_id, entry: entry.payload["term"])

    with pytest.raises(store.HistoryConflict) as caught:
        record_retirement._refuse_retiring_referenced(
            source, updated, {"t-target"}, approval=False, curator=True)
    assert str(caught.value) == expected_message


@pytest.mark.asyncio
@pytest.mark.parametrize("planned", ["three"], indirect=True)
async def test_chat_prep_preview_surfaces_pending_records_and_unlocks_after_curator_removal(planned, monkeypatch):
    """Chat prep preview surfaces pending records before a workspace exists and unlocks after curator removal."""
    from dataclasses import replace
    from uuid import UUID, uuid4
    from src.lib.curation_workspace import curation_prep_invocation
    from src.lib.curation_workspace.models import CurationExtractionResultRecord
    from src.lib.curation_workspace.record_retirement_service import retire
    from src.lib.domain_envelopes.persistence import write_domain_envelope_checkpoint
    from src.lib.domain_packs.materialization import DomainPackMetadataReviewRowMaterializer
    from src.lib.validation_review import decisions
    from src.schemas.curation_workspace import CurationExtractionSourceKind
    from src.schemas.workspace_review import WorkspaceRecordRetireRequest
    from tests.integration.persistence.test_chat_review_adapter import checkpoint_provider, entries_for
    from tests.unit.lib.domain_packs.test_validator_dispatch import _result_payload

    item = planned
    monkeypatch.setattr("src.lib.validation_review.validator_adapter._default_package_scoped_validator_runner",
        lambda: lambda request, binding, **kw: {**_result_payload(request, resolved_values={"curie": "ECO:correct"}), "resolved_objects": []})
    monkeypatch.setattr("src.lib.validation_review.validator_adapter._default_package_scoped_validator_batch_runner",
        lambda: lambda *a, **k: pytest.fail("Unexpected batch"))
    monkeypatch.setattr("src.lib.curation_workspace.adapter_registry.resolve_curation_domain_pack_by_id",
        lambda _: item.pack)
    materializer = DomainPackMetadataReviewRowMaterializer(item.pack.metadata)
    monkeypatch.setattr("src.lib.domain_packs.materialization._registered_materializer_for",
        lambda _: materializer)
    monkeypatch.setattr("src.lib.curation_workspace.curation_prep_service._review_row_materializer_for_extraction_result",
        lambda *a, **kw: materializer)
    monkeypatch.setattr(curation_prep_invocation, "count_session_text_messages", lambda **_kwargs: 2)

    await item.adapter.initial()
    targets = [obj.metadata["validation_history"]["target_id"] for obj in item.plan.envelope.extracted_objects]
    pending_root = targets[2]
    chat_session_id = f"chat-pre-prep-{uuid4().hex}"

    with store.SessionLocal.begin() as db:
        source_record = CurationExtractionResultRecord(
            document_id=UUID(item.scope.document_id), adapter_key="fixture",
            agent_key="fixture_extractor", source_kind=CurationExtractionSourceKind.CHAT,
            origin_session_id=chat_session_id, user_id=item.scope.owner_id, candidate_count=3,
            payload_json=item.plan.envelope.model_dump(mode="json"),
            extraction_metadata={"chat_review": {
                "history_scope_id": item.scope.session_id,
                "artifact_id": item.aid,
                "episode_id": item.ep,
            }})
        db.add(source_record)
        db.flush()
        source_id = source_record.id

    base_checkpoint = checkpoint_provider(item)
    with store.SessionLocal.begin() as db:
        write_domain_envelope_checkpoint(
            db, replace(base_checkpoint(), adapter_key="fixture", source_extraction_result_id=str(source_id)))

    # Accept the first two records and leave the third pending (no CurationReviewSession exists).
    all_entries = entries_for(item, "accept")
    with store.SessionLocal() as db:
        keep_entries = [
            entry for entry in all_entries
            if pending_root not in store._target_lineage(db, item.aid, entry["decision_unit_id"])
        ]
    decisions.record_decisions(
        ReviewContext(item.scope, item.ep, "supervisor"),
        checkpoint_request=replace(base_checkpoint(), adapter_key="fixture", source_extraction_result_id=str(source_id)),
        operation_id="accept-two-for-chat-preview",
        entries=keep_entries,
    )

    with store.SessionLocal() as db:
        blocked = curation_prep_invocation.build_chat_curation_prep_preview(
            session_id=chat_session_id, user_id=item.scope.owner_id, db=db)
    assert blocked.ready is False
    assert blocked.retired_records == []
    assert len(blocked.pending_records) == 1
    pending = blocked.pending_records[0]
    assert pending["envelope_id"] == item.plan.envelope.envelope_id
    assert pending["target_id"] == pending_root
    assert pending["version"] == 0
    assert pending["label"]

    # Remove the pending record using the exact fields from the preview.
    retire(
        pending["envelope_id"],
        owner_id=item.scope.owner_id,
        groups=(),
        request=WorkspaceRecordRetireRequest(
            request_id=uuid4(),
            target_id=UUID(pending["target_id"]),
            expected_version=pending["version"],
            reason="Out-of-scope background mention",
        ),
    )

    with store.SessionLocal() as db:
        unlocked = curation_prep_invocation.build_chat_curation_prep_preview(
            session_id=chat_session_id, user_id=item.scope.owner_id, db=db)
    assert unlocked.ready is True
    assert unlocked.pending_records == []
    assert unlocked.preparable_candidate_count == 2
    assert len(unlocked.retired_records) == 1
    assert unlocked.retired_records[0]["target_id"] == pending_root
    assert unlocked.retired_records[0]["retired_by"] == "curator"
    assert unlocked.retired_records[0]["reason"] == "Out-of-scope background mention"


@pytest.mark.asyncio
async def test_mixed_chat_with_one_ready_and_one_pending_result_blocks_preview_and_prep_until_removed(
    planned, monkeypatch,
):
    """A ready sibling extraction must never let a chat with a pending chat_review result bypass prep checks."""
    from dataclasses import replace
    from uuid import UUID, uuid4
    from src.lib.curation_workspace import curation_prep_invocation
    from src.lib.curation_workspace.models import CurationExtractionResultRecord
    from src.lib.curation_workspace.record_retirement_service import retire
    from src.lib.domain_envelopes.persistence import DomainEnvelopeCheckpointRequest, write_domain_envelope_checkpoint
    from src.lib.domain_packs.materialization import DomainPackMetadataReviewRowMaterializer
    from src.lib.domain_packs.validator_dispatch import ValidatorRuntimeContext, prepare_validator_dispatch
    from src.lib.validation_history import runtime
    from src.lib.validation_review import admission, decisions
    from src.lib.validation_review.validator_adapter import ValidatorAdapter, save_plan
    from src.schemas.curation_workspace import CurationExtractionSourceKind
    from src.schemas.domain_envelope import CuratableObjectEnvelope, DomainEnvelope
    from src.schemas.workspace_review import WorkspaceRecordRetireRequest
    from tests.integration.persistence.test_chat_review_adapter import checkpoint_provider, entries_for
    from tests.unit.lib.domain_packs.test_validator_dispatch import _result_payload

    item = planned
    materializer = DomainPackMetadataReviewRowMaterializer(item.pack.metadata)
    monkeypatch.setattr("src.lib.validation_review.validator_adapter._default_package_scoped_validator_runner",
        lambda: lambda request, binding, **kw: {**_result_payload(request, resolved_values={"curie": "ECO:correct"}), "resolved_objects": []})
    monkeypatch.setattr("src.lib.validation_review.validator_adapter._default_package_scoped_validator_batch_runner",
        lambda: lambda *a, **k: pytest.fail("Unexpected batch"))
    monkeypatch.setattr("src.lib.curation_workspace.adapter_registry.resolve_curation_domain_pack_by_id",
        lambda _: item.pack)
    monkeypatch.setattr("src.lib.domain_packs.materialization._registered_materializer_for", lambda _: materializer)
    monkeypatch.setattr("src.lib.curation_workspace.curation_prep_service._review_row_materializer_for_extraction_result",
        lambda *a, **kw: materializer)
    monkeypatch.setattr(curation_prep_invocation, "count_session_text_messages", lambda **_kwargs: 2)

    chat_session_id = f"chat-mixed-{uuid4().hex}"

    # Result 1 (ready): accept all records and publish finalized projection.
    await item.adapter.initial()
    with store.SessionLocal.begin() as db:
        ready_source = CurationExtractionResultRecord(
            document_id=UUID(item.scope.document_id), adapter_key="fixture",
            agent_key="fixture_extractor", source_kind=CurationExtractionSourceKind.CHAT,
            origin_session_id=chat_session_id, user_id=item.scope.owner_id, candidate_count=1,
            payload_json=item.plan.envelope.model_dump(mode="json"),
            extraction_metadata={"chat_review": {
                "history_scope_id": item.scope.session_id,
                "artifact_id": item.aid,
                "episode_id": item.ep,
            }})
        db.add(ready_source)
        db.flush()
        ready_source_id = ready_source.id
    decisions.record_decisions(
        ReviewContext(item.scope, item.ep, "supervisor"),
        checkpoint_request=replace(checkpoint_provider(item)(), adapter_key="fixture",
                                   source_extraction_result_id=str(ready_source_id)),
        operation_id="accept-ready-result",
        entries=entries_for(item, "accept"),
    )

    # Result 2 (pending): capture a second envelope in the same chat session and leave its record pending.
    pending_env = DomainEnvelope(
        envelope_id=uuid4().hex, domain_pack_id=item.pack.pack_id,
        extracted_objects=[CuratableObjectEnvelope(
            object_type="Annotation", pending_ref_id="pending-two",
            payload={"term": "Pending Record", "curie": "ECO:2"})],
    )
    pending_env = runtime.capture_extraction(
        scope=item.scope, producer_id="pending:" + uuid4().hex,
        envelope=pending_env, typed=pending_env.model_dump(mode="json"), provenance={},
    )
    runtime_context = ValidatorRuntimeContext(
        user_id=item.scope.owner_id, document_id=item.scope.document_id, authenticated_groups=())
    pending_plan = prepare_validator_dispatch(pending_env, item.pack, runtime_context=runtime_context)
    pending_plan_ref = save_plan(pending_plan, context=runtime_context)
    pending_aid = pending_plan.history_binding.artifact_id
    pending_ep = pending_plan.envelope.metadata["review_episode_id"]
    pending_sid = admission.create_scope(item.scope, operation_id=uuid4().hex, kind="document_run", targets=1, episodes=1)
    admission.attach_episode(item.scope, artifact_id=pending_aid, episode_id=pending_ep, scope_id=pending_sid)
    pending_adapter = ValidatorAdapter(item.scope, pending_aid, pending_ep, pending_plan_ref, authenticated_groups=())
    await pending_adapter.initial()
    pending_root = pending_plan.envelope.extracted_objects[0].metadata["validation_history"]["target_id"]

    with store.SessionLocal.begin() as db:
        pending_source = CurationExtractionResultRecord(
            document_id=UUID(item.scope.document_id), adapter_key="fixture",
            agent_key="fixture_extractor", source_kind=CurationExtractionSourceKind.CHAT,
            origin_session_id=chat_session_id, user_id=item.scope.owner_id, candidate_count=1,
            payload_json=pending_plan.envelope.model_dump(mode="json"),
            extraction_metadata={"chat_review": {
                "history_scope_id": item.scope.session_id,
                "artifact_id": pending_aid,
                "episode_id": pending_ep,
            }})
        db.add(pending_source)
        db.flush()
        write_domain_envelope_checkpoint(db, DomainEnvelopeCheckpointRequest(
            project_key="fixture", envelope=pending_plan.envelope, expected_revision=0,
            document_id=item.scope.document_id, adapter_key="fixture",
            source_extraction_result_id=str(pending_source.id)))

    # Both preview AND POST /prep validation must block despite Result 1 being ready.
    with store.SessionLocal() as db:
        blocked = curation_prep_invocation.build_chat_curation_prep_preview(
            session_id=chat_session_id, user_id=item.scope.owner_id, db=db)
        assert blocked.ready is False
        assert len(blocked.pending_records) == 1
        assert blocked.pending_records[0]["target_id"] == pending_root
        with pytest.raises(ValueError, match="still pending review"):
            curation_prep_invocation.validate_chat_curation_prep_request(
                session_id=chat_session_id, user_id=item.scope.owner_id, db=db)

    # Removing the pending record unblocks both preview and POST /prep validation.
    pending_entry = blocked.pending_records[0]
    retire(
        pending_entry["envelope_id"], owner_id=item.scope.owner_id, groups=(),
        request=WorkspaceRecordRetireRequest(
            request_id=uuid4(), target_id=UUID(pending_entry["target_id"]),
            expected_version=pending_entry["version"], reason="Out of scope"),
    )

    with store.SessionLocal() as db:
        unlocked = curation_prep_invocation.build_chat_curation_prep_preview(
            session_id=chat_session_id, user_id=item.scope.owner_id, db=db)
        assert unlocked.ready is True
        assert unlocked.pending_records == []
        assert unlocked.preparable_candidate_count == 1
        _, adapter_keys = curation_prep_invocation.validate_chat_curation_prep_request(
            session_id=chat_session_id, user_id=item.scope.owner_id, db=db)
        assert adapter_keys == ["fixture"]


@pytest.mark.asyncio
async def test_stopped_chat_review_with_no_prior_envelope_checkpoint_surfaces_pending_and_retires(
    planned, monkeypatch,
):
    """A stopped chat review with no DomainEnvelopeModel row yet still surfaces pending records and supports retire."""
    from uuid import UUID, uuid4
    from src.lib.curation_workspace import curation_prep_invocation
    from src.lib.curation_workspace.models import CurationExtractionResultRecord, DomainEnvelopeModel
    from src.lib.curation_workspace.record_retirement_service import retire
    from src.lib.curation_workspace.session_ownership import envelope_visible_to
    from src.lib.domain_packs.materialization import DomainPackMetadataReviewRowMaterializer
    from src.schemas.curation_workspace import CurationExtractionSourceKind
    from src.schemas.workspace_review import WorkspaceRecordRetireRequest

    item = planned
    materializer = DomainPackMetadataReviewRowMaterializer(item.pack.metadata)
    monkeypatch.setattr("src.lib.curation_workspace.adapter_registry.resolve_curation_domain_pack_by_id",
        lambda _: item.pack)
    monkeypatch.setattr("src.lib.domain_packs.materialization._registered_materializer_for", lambda _: materializer)
    monkeypatch.setattr("src.lib.curation_workspace.curation_prep_service._review_row_materializer_for_extraction_result",
        lambda *a, **kw: materializer)
    monkeypatch.setattr(curation_prep_invocation, "count_session_text_messages", lambda **_kwargs: 1)

    target = item.plan.envelope.extracted_objects[0].metadata["validation_history"]["target_id"]
    envelope_id = item.plan.envelope.envelope_id
    chat_session_id = f"chat-stopped-no-checkpoint-{uuid4().hex}"

    # Persist ONLY the CurationExtractionResultRecord (no DomainEnvelopeModel checkpoint exists).
    with store.SessionLocal.begin() as db:
        assert db.get(DomainEnvelopeModel, envelope_id) is None
        db.add(CurationExtractionResultRecord(
            document_id=UUID(item.scope.document_id), adapter_key="fixture",
            agent_key="fixture_extractor", source_kind=CurationExtractionSourceKind.CHAT,
            origin_session_id=chat_session_id, user_id=item.scope.owner_id, candidate_count=1,
            payload_json=item.plan.envelope.model_dump(mode="json"),
            extraction_metadata={"chat_review": {
                "history_scope_id": item.scope.session_id,
                "artifact_id": item.aid,
                "episode_id": item.ep,
            }}))

    with store.SessionLocal() as db:
        assert envelope_visible_to(db, envelope_id, item.scope.owner_id) is True
        assert envelope_visible_to(db, envelope_id, "other-curator") is False
        blocked = curation_prep_invocation.build_chat_curation_prep_preview(
            session_id=chat_session_id, user_id=item.scope.owner_id, db=db)

    assert blocked.ready is False
    assert len(blocked.pending_records) == 1
    pending = blocked.pending_records[0]
    assert pending["envelope_id"] == envelope_id
    assert pending["target_id"] == target
    assert pending["version"] == 0

    # Retiring writes the first DomainEnvelopeModel checkpoint (rev 1) and unlocks prep.
    retired = retire(
        pending["envelope_id"], owner_id=item.scope.owner_id, groups=(),
        request=WorkspaceRecordRetireRequest(
            request_id=uuid4(), target_id=UUID(pending["target_id"]),
            expected_version=pending["version"], reason="Stopped review record is out of scope"),
    )
    assert retired["retired"] is True
    assert retired["publication"]["ready"] is True

    with store.SessionLocal() as db:
        row = db.get(DomainEnvelopeModel, envelope_id)
        assert row is not None and row.revision == 1
        unlocked = curation_prep_invocation.build_chat_curation_prep_preview(
            session_id=chat_session_id, user_id=item.scope.owner_id, db=db)
    assert unlocked.ready is True
    assert unlocked.pending_records == []
    assert len(unlocked.retired_records) == 1
    assert unlocked.retired_records[0]["retired_by"] == "curator"


def test_envelope_level_blocker_does_not_list_records_as_removable(planned, monkeypatch):
    """An envelope-level blocker (target_id=None) blocks prep without asking the curator to remove records."""
    from dataclasses import replace
    from uuid import UUID, uuid4
    from src.lib.curation_workspace import curation_prep_invocation
    from src.lib.curation_workspace.models import CurationExtractionResultRecord
    from src.lib.domain_envelopes.persistence import write_domain_envelope_checkpoint
    from src.lib.domain_packs.materialization import DomainPackMetadataReviewRowMaterializer
    from src.schemas.curation_workspace import CurationExtractionSourceKind
    from tests.integration.persistence.test_chat_review_adapter import checkpoint_provider

    item = planned
    materializer = DomainPackMetadataReviewRowMaterializer(item.pack.metadata)
    monkeypatch.setattr("src.lib.curation_workspace.adapter_registry.resolve_curation_domain_pack_by_id",
        lambda _: item.pack)
    monkeypatch.setattr("src.lib.domain_packs.materialization._registered_materializer_for", lambda _: materializer)
    monkeypatch.setattr("src.lib.curation_workspace.curation_prep_service._review_row_materializer_for_extraction_result",
        lambda *a, **kw: materializer)
    monkeypatch.setattr(curation_prep_invocation, "count_session_text_messages", lambda **_kwargs: 1)

    chat_session_id = f"chat-env-blocker-{uuid4().hex}"
    with store.SessionLocal.begin() as db:
        source_record = CurationExtractionResultRecord(
            document_id=UUID(item.scope.document_id), adapter_key="fixture",
            agent_key="fixture_extractor", source_kind=CurationExtractionSourceKind.CHAT,
            origin_session_id=chat_session_id, user_id=item.scope.owner_id, candidate_count=1,
            payload_json=item.plan.envelope.model_dump(mode="json"),
            extraction_metadata={"chat_review": {
                "history_scope_id": item.scope.session_id,
                "artifact_id": item.aid,
                "episode_id": item.ep,
            }})
        db.add(source_record)
        db.flush()
        write_domain_envelope_checkpoint(
            db, replace(checkpoint_provider(item)(), adapter_key="fixture",
                        source_extraction_result_id=str(source_record.id)))

    monkeypatch.setattr(
        "src.lib.validation_history.selections.manifest_in_transaction",
        lambda *args, **kwargs: {
            "ready": False, "sha256": "env-blocked-sha", "episode_id": item.ep, "units": [],
            "blockers": [{"code": "required_validator_unavailable", "target_id": None}],
        },
    )

    with store.SessionLocal() as db:
        preview = curation_prep_invocation.build_chat_curation_prep_preview(
            session_id=chat_session_id, user_id=item.scope.owner_id, db=db)

    assert preview.ready is False
    assert preview.pending_records == []
    assert preview.blocking_reasons == [
        "A required validation check could not run for these results. "
        "Refresh or re-run review before preparing for curation."
    ]


@pytest.mark.asyncio
async def test_decide_record_retirement_closes_episode_and_allows_idempotent_replay(planned):
    """Approving retirement of the final pending record closes the episode while preserving exact operation replay."""
    from src.lib.validation_review import admission
    from src.models.sql.validation_review import ValidationReviewEpisode
    from tests.integration.persistence.test_chat_review_adapter import checkpoint_provider

    item = planned
    context, ref, target = proposal(item)
    checkpoint = checkpoint_provider(item)
    with store.SessionLocal() as db:
        assert db.get(ValidationReviewEpisode, item.ep).state == "open"
        digest = selections.source_state_digest(db, item.aid)

    arguments = dict(
        operation_id="retire-final-closes-episode",
        contribution_ref=ref,
        retirement_decision="approve",
        expected_source_sha=digest,
        reason="Outside requested task",
    )
    result = await item.adapter.select_source(context, checkpoint, **arguments)
    assert result["retired"] is True
    assert result["publication"]["ready"] is True

    with store.SessionLocal() as db:
        assert db.get(ValidationReviewEpisode, item.ep).state == "complete"
        assert store._current(db, item.aid, target)["active"] is False

    # Exact replay of the closing operation returns the saved result idempotently.
    assert await item.adapter.select_source(context, checkpoint, **arguments) == result

    # A new non-matching operation sees the closed episode and is refused.
    with pytest.raises(admission.ReviewStopped, match="complete"):
        await item.adapter.select_source(
            context,
            checkpoint,
            operation_id="retire-after-close",
            contribution_ref=ref,
            retirement_decision="decline",
            expected_source_sha=result["source_state_sha256"],
            reason="Should fail because episode is complete",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("initial_state,expected_state", [("open", "complete"), ("cancelled", "cancelled")])
async def test_curator_retire_closes_open_episode_and_preserves_terminal_state(
    planned, initial_state, expected_state,
):
    """Curator retirement closes an open episode once obligations are satisfied, without overwriting other states."""
    from src.lib.domain_envelopes.persistence import write_domain_envelope_checkpoint
    from src.lib.validation_review import admission
    from src.models.sql.validation_review import ValidationReviewEpisode
    from tests.integration.persistence.test_chat_review_adapter import checkpoint_provider

    item = planned
    context, ref, target = proposal(item)
    checkpoint = checkpoint_provider(item)
    with store.SessionLocal.begin() as db:
        write_domain_envelope_checkpoint(db, checkpoint())
        db.get(ValidationReviewEpisode, item.ep).state = initial_state

    curator = ReviewContext(item.scope, item.ep, item.scope.owner_id, actor_type="curator")
    arguments = dict(
        operation_id=f"curator-retire-{initial_state}",
        retire_target_id=target,
        expected_version=0,
        reason="Curator removed final pending record",
    )
    result = await item.adapter.select_source(curator, checkpoint, **arguments)
    assert result["retired"] is True
    assert result["publication"]["ready"] is True

    with store.SessionLocal() as db:
        assert db.get(ValidationReviewEpisode, item.ep).state == expected_state

    # Exact curator replay remains idempotent after state transition.
    assert await item.adapter.select_source(curator, checkpoint, **arguments) == result

    # A subsequent non-matching agent operation properly observes the closed episode state.
    with pytest.raises(admission.ReviewStopped, match=expected_state):
        await item.adapter.select_source(
            context,
            checkpoint,
            operation_id=f"agent-after-curator-retire-{initial_state}",
            contribution_ref=ref,
            retirement_decision="decline",
            expected_source_sha=result["source_state_sha256"],
            reason="Should observe closed episode",
        )


@pytest.mark.asyncio
async def test_exact_replay_after_closing_save_skips_domain_pack_and_checkpoint_lookup(planned, monkeypatch):
    """checkpoint_provider runs outside open DB transactions, and exact replay skips pack and checkpoint lookups."""
    from sqlalchemy import event
    from src.models.sql.validation_review import ValidationReviewEpisode
    from tests.integration.persistence.test_chat_review_adapter import checkpoint_provider

    item = planned
    context, ref, _ = proposal(item)
    checkpoint = checkpoint_provider(item)
    with store.SessionLocal() as db:
        digest = selections.source_state_digest(db, item.aid)

    pool = store.SessionLocal.kw["bind"].pool
    checked_out = 0

    def on_checkout(*_args):
        nonlocal checked_out
        checked_out += 1

    def on_checkin(*_args):
        nonlocal checked_out
        checked_out -= 1

    checkpoint_calls = 0

    def checked_checkpoint():
        nonlocal checkpoint_calls
        assert checked_out == 0, "checkpoint_provider must not be called while a DB connection is open"
        checkpoint_calls += 1
        return checkpoint()

    arguments = dict(
        operation_id="retire-before-pack-unavailable",
        contribution_ref=ref,
        retirement_decision="approve",
        expected_source_sha=digest,
        reason="Outside requested task",
    )
    event.listen(pool, "checkout", on_checkout)
    event.listen(pool, "checkin", on_checkin)
    try:
        result = await item.adapter.select_source(context, checked_checkpoint, **arguments)
    finally:
        event.remove(pool, "checkout", on_checkout)
        event.remove(pool, "checkin", on_checkin)
    assert checkpoint_calls == 1
    assert result["publication"]["ready"] is True
    with store.SessionLocal() as db:
        assert db.get(ValidationReviewEpisode, item.ep).state == "complete"

    monkeypatch.setattr(
        "src.lib.curation_workspace.adapter_registry.resolve_curation_domain_pack_by_id",
        lambda _pack_id: None,
    )

    def unexpected_checkpoint():
        raise AssertionError("checkpoint_provider must not be called on exact replay")

    assert await item.adapter.select_source(context, unexpected_checkpoint, **arguments) == result


def test_decide_record_retirement_scopes_operation_id_per_episode(planned):
    """Two episodes on the same artifact using the same operation_id never replay or collide across episodes."""
    from uuid import uuid4
    from src.lib.validation_review import admission

    item = planned
    context1, ref, _ = proposal(item)
    with store.SessionLocal.begin() as db:
        digest = selections.source_state_digest(db, item.aid)
        first = decide_in_transaction(
            db, context1, operation_id="shared-op", contribution_ref=ref,
            retirement_decision="decline", expected_source_sha=digest,
            reason="Keep record in round 1", source_envelope=item.plan.envelope,
            rebuild_inputs=lambda db, envelope: {}, publish=lambda *args: {},
        )

    with store.SessionLocal() as db:
        previous = selections.effective_episode(db, store._fact(db, item.aid, item.ep))
    ep2 = selections.start_episode(item.scope, item.aid, episode={
        "episode_id": str(uuid4()),
        "reason": "Second review round on same artifact",
        "obligations": previous["obligations"],
    })
    parent = admission.create_scope(item.scope, operation_id=str(uuid4()), kind="workspace_operation", targets=2, episodes=1)
    sid = admission.create_scope(item.scope, operation_id=str(uuid4()), kind="document_run", targets=2, episodes=1, parent_id=parent)
    admission.attach_episode(
        item.scope, artifact_id=item.aid, episode_id=ep2, scope_id=sid,
        predecessor_id=item.ep, renewal_actor_id=item.scope.owner_id,
        renewal_reason="Second review round", curator_round=True,
    )
    context2 = ReviewContext(item.scope, ep2, "supervisor")

    # Episode 2 with the exact same operation_id and arguments creates its own decision instead of replaying episode 1.
    with store.SessionLocal.begin() as db:
        second = decide_in_transaction(
            db, context2, operation_id="shared-op", contribution_ref=ref,
            retirement_decision="decline", expected_source_sha=digest,
            reason="Keep record in round 1", source_envelope=item.plan.envelope,
            rebuild_inputs=lambda db, envelope: {}, publish=lambda *args: {},
        )
    assert second["decision_id"] != first["decision_id"]

    # Same-episode exact replays return each episode's own saved response.
    with store.SessionLocal.begin() as db:
        assert decide_in_transaction(
            db, context1, operation_id="shared-op", contribution_ref=ref,
            retirement_decision="decline", expected_source_sha=digest,
            reason="Keep record in round 1", source_envelope=item.plan.envelope,
            rebuild_inputs=lambda db, envelope: {}, publish=lambda *args: {},
        ) == first
        assert decide_in_transaction(
            db, context2, operation_id="shared-op", contribution_ref=ref,
            retirement_decision="decline", expected_source_sha=digest,
            reason="Keep record in round 1", source_envelope=item.plan.envelope,
            rebuild_inputs=lambda db, envelope: {}, publish=lambda *args: {},
        ) == second
